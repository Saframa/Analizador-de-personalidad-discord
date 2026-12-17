"""
Orquestador CLI del Pipeline de Inteligencia Artificial (Fase 2)
Procesa sesiones de audio de Discord:
1. Valida el Contrato A (session_metadata.json).
2. Ejecuta Silero VAD y detecta solapamientos entre pistas de audio.
3. Transcribe el habla con faster-whisper en CUDA FP16 con léxico uruguayo/rioplatense.
4. Genera el Contrato B (transcript.json) ordenado cronológicamente.
5. Cura y normaliza muestras de voz de 30-60s para clonación en Fase 5.
6. Libera la memoria VRAM de la GPU al finalizar.
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import zipfile

# Desactivar telemetría de wandb para evitar captura de consola inestable en Windows
os.environ["WANDB_MODE"] = "disabled"
os.environ["WANDB_SILENT"] = "true"

# En Windows, evitar que subprocess sin consola lance OSError [Errno 22] al hacer print()
class SafeStream:
    def __init__(self, stream):
        self._stream = stream
    def write(self, s):
        try:
            return self._stream.write(s)
        except Exception:
            return len(s)
    def flush(self):
        try:
            return self._stream.flush()
        except Exception:
            pass
    def __getattr__(self, name):
        return getattr(self._stream, name)

if sys.platform == "win32":
    if sys.stdout is not None:
        sys.stdout = SafeStream(sys.stdout)
    if sys.stderr is not None:
        sys.stderr = SafeStream(sys.stderr)

# Asegurar importación de core
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
if CURRENT_DIR not in sys.path:
    sys.path.insert(0, CURRENT_DIR)

from core.contracts.models import (
    SessionMetadata,
    SessionTranscript,
    UserProfile,
    Utterance,
)
from core.context.threader import DiscourseThreader
from core.curator.voice_curator import VoiceCurator
from core.profiler.gemini_analyzer import GeminiProfiler
from core.profiler.metrics import compute_user_metrics, compute_social_and_temporal_metrics
from core.profiler.profile_synthesizer import ProfileSynthesizer
from core.user_manager.manager import UserManager
from core.stt.transcriber import WhisperTranscriber, release_gpu_memory
from core.tts.cloner import get_voice_cloner, release_tts_gpu_memory
from core.tts.player import play_audio_file
from core.twin.chat_session import DigitalTwinChat
from core.vad.overlap_detector import (
    extract_non_overlapping_intervals,
    find_overlapping_speakers,
)
from core.vad.silero import SileroVADDetector
from core.session_reconciler import reconcile_orphan_sessions, is_session_active
from core.db.sync import sync_all
from core.watcher_signal import WatcherSignalListener

# Cargar variables de entorno (.env)
from dotenv import load_dotenv

load_dotenv(os.path.join(CURRENT_DIR, ".env"))
load_dotenv(os.path.join(CURRENT_DIR, "..", "..", ".env"))
load_dotenv(os.path.join(CURRENT_DIR, "..", "voice-recorder", ".env"))

# Configurar ffmpeg en PATH global si existe imageio_ffmpeg
try:
    import imageio_ffmpeg
    import shutil
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    ffmpeg_dir = os.path.dirname(ffmpeg_exe)
    target_ffmpeg = os.path.join(ffmpeg_dir, "ffmpeg.exe")
    if not os.path.exists(target_ffmpeg):
        shutil.copyfile(ffmpeg_exe, target_ffmpeg)
    if ffmpeg_dir not in os.environ.get("PATH", ""):
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
except Exception:
    pass

# Configurar torch/lib en PATH y DLL directory para CTranslate2 / faster-whisper en Windows
try:
    import torch
    torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
    if os.path.exists(torch_lib):
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(torch_lib)
        if torch_lib not in os.environ.get("PATH", ""):
            os.environ["PATH"] = torch_lib + os.pathsep + os.environ.get("PATH", "")
except Exception:
    pass

# Configurar stdout/stderr en UTF-8 para Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
logger = logging.getLogger("ai_pipeline")


def setup_logging(base_storage_dir: str) -> logging.Logger:
    """Configura logging profesional rotativo en archivo (logs/pipeline.log) y en consola."""
    logs_dir = os.path.join(base_storage_dir, "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_file = os.path.join(logs_dir, "pipeline.log")

    logger.setLevel(logging.INFO)
    if not logger.handlers:
        formatter = logging.Formatter(
            fmt="[%(asctime)s] [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Handler de archivo rotativo (10 MB por archivo, conserva 5 archivos históricos)
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.INFO)
        logger.addHandler(file_handler)

        # Handler de consola
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        console_handler.setLevel(logging.INFO)
        logger.addHandler(console_handler)

    return logger


def create_daily_backup(base_storage_dir: str) -> Optional[str]:
    """
    Genera automáticamente una copia de seguridad comprimida diaria de storage/profiles/
    en storage/backups/profiles_backup_YYYY-MM-DD.zip.
    Elimina copias con más de 30 días de antigüedad para no ocupar espacio.
    """
    profiles_dir = os.path.join(base_storage_dir, "profiles")
    if not os.path.exists(profiles_dir):
        return None

    backups_dir = os.path.join(base_storage_dir, "backups")
    os.makedirs(backups_dir, exist_ok=True)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    backup_filename = f"profiles_backup_{today_str}.zip"
    backup_filepath = os.path.join(backups_dir, backup_filename)

    # Si ya se generó el backup de hoy, no duplicar trabajo
    if os.path.exists(backup_filepath):
        return backup_filepath

    try:
        with zipfile.ZipFile(backup_filepath, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _, files in os.walk(profiles_dir):
                for f in files:
                    full_p = os.path.join(root, f)
                    rel_p = os.path.relpath(full_p, profiles_dir)
                    zf.write(full_p, rel_p)

        logger.info(f"💾 [BACKUP DIARIO] Copia de seguridad generada: storage/backups/{backup_filename}")

        # Purgar backups con más de 30 días
        now_ts = time.time()
        for bf in glob.glob(os.path.join(backups_dir, "profiles_backup_*.zip")):
            if os.path.isfile(bf):
                age_days = (now_ts - os.path.getmtime(bf)) / 86400.0
                if age_days > 30.0:
                    os.remove(bf)
                    logger.info(f"🧹 [BACKUP ROTADO] Eliminada copia antigua ({age_days:.0f} días): {os.path.basename(bf)}")

        return backup_filepath
    except Exception as e:
        logger.warning(f"⚠️ [BACKUP] No se pudo crear copia de seguridad diaria: {e}")
        return None


def resolve_session_path(session_arg: str, base_storage_dir: str) -> str:
    """Resuelve la ruta absoluta al directorio de la sesión solicitada."""
    raw_sessions_dir = os.path.join(base_storage_dir, "raw_sessions")
    if not os.path.exists(raw_sessions_dir):
        raise FileNotFoundError(f"Directorio no encontrado: {raw_sessions_dir}")

    if session_arg == "all":
        return "all"

    if session_arg == "latest":
        candidates = sorted(
            [
                d
                for d in glob.glob(os.path.join(raw_sessions_dir, "*"))
                if os.path.isdir(d) and os.path.exists(os.path.join(d, "session_metadata.json"))
            ]
        )
        if not candidates:
            raise FileNotFoundError(f"No se encontraron sesiones con metadata en {raw_sessions_dir}")
        return candidates[-1]

    # Si se pasó un ID de sesión o ruta directa
    if os.path.isdir(session_arg):
        return os.path.abspath(session_arg)

    session_path = os.path.join(raw_sessions_dir, session_arg)
    if os.path.isdir(session_path):
        return session_path

    raise FileNotFoundError(f"No se encontró la sesión: {session_arg}")


def process_session(
    session_dir: str,
    model_size: str = "large-v3",
    curate_samples: bool = True,
    base_storage_dir: str = "",
) -> SessionTranscript:
    """Ejecuta el pipeline completo de transcripción y curación para una sesión."""
    metadata_file = os.path.join(session_dir, "session_metadata.json")
    if not os.path.exists(metadata_file):
        raise FileNotFoundError(f"session_metadata.json no existe en {session_dir}")

    print("\n" + "=" * 65)
    print(f"🎙️  PROCESANDO SESION: {os.path.basename(session_dir)}")
    print("=" * 65)

    # 1. Cargar y validar Contrato A
    with open(metadata_file, "r", encoding="utf-8") as f:
        metadata = SessionMetadata.model_validate_json(f.read())
    print(f"[1/5] Contrato A validado correctamente:")
    print(f"      Canal: #{metadata.channel_name} | Duracion: {metadata.duration_seconds:.1f}s")
    print(f"      Participantes: {len(metadata.participants)}")

    # 2. Silero VAD para cada participante
    print("\n[2/5] Ejecutando Silero VAD para detectar intervalos de actividad vocal...")
    vad_detector = SileroVADDetector()
    all_speakers_intervals: Dict[str, List[Tuple[float, float]]] = {}

    for participant in metadata.participants:
        user_id = participant.user_id
        audio_info = metadata.audio_files.get(user_id)
        if not audio_info:
            all_speakers_intervals[user_id] = []
            continue

        audio_file_path = os.path.join(session_dir, audio_info.filename)
        if not os.path.exists(audio_file_path) or audio_info.size_bytes <= 100:
            print(f"      • {participant.display_name} ({user_id}): Sin audio grabado")
            all_speakers_intervals[user_id] = []
            continue

        intervals = vad_detector.detect_speech_intervals(audio_file_path)
        all_speakers_intervals[user_id] = intervals
        print(f"      • {participant.display_name} ({user_id}): {len(intervals)} intervalos de voz detectados")

    # 3. Transcripción con faster-whisper en CUDA
    print(f"\n[3/5] Transcribiendo pistas de audio con faster-whisper ({model_size}) en CUDA...")
    participant_map = {p.user_id: p for p in metadata.participants}
    raw_utterances: List[Utterance] = []

    with WhisperTranscriber(model_size=model_size, device="cuda", compute_type="float16") as transcriber:
        for user_id, intervals in all_speakers_intervals.items():
            if not intervals:
                continue

            audio_info = metadata.audio_files[user_id]
            audio_file_path = os.path.join(session_dir, audio_info.filename)
            participant = participant_map[user_id]

            print(f"      Transcribiendo a {participant.display_name} ({participant.username})...")
            segments = transcriber.transcribe_file(audio_file_path)

            for seg in segments:
                # Detectar solapamiento con otros participantes
                overlapping = find_overlapping_speakers(
                    speaker_id=user_id,
                    start=seg["start"],
                    end=seg["end"],
                    all_speakers_intervals=all_speakers_intervals,
                )

                utterance = Utterance(
                    id=1,  # Asignado luego de ordenar
                    user_id=user_id,
                    username=participant.username,
                    start_time=seg["start"],
                    end_time=seg["end"],
                    duration=seg["duration"],
                    text=seg["text"],
                    confidence=seg["confidence"],
                    overlapping_speakers=overlapping,
                )
                raw_utterances.append(utterance)

    # 4. Ordenar cronológicamente y asignar IDs correlativos
    print("\n[4/5] Ensamblando y ordenando transcripción cronológica...")
    raw_utterances.sort(key=lambda u: u.start_time)
    for idx, u in enumerate(raw_utterances, start=1):
        u.id = idx

    transcript = SessionTranscript(
        version="1.0.0",
        session_id=metadata.session_id,
        processed_at=datetime.now(timezone.utc),
        model=f"faster-whisper/{model_size}",
        utterances=raw_utterances,
    )

    transcript_output_path = os.path.join(session_dir, "transcript.json")
    transcript.save_atomic(transcript_output_path)
    print(f"      [OK] transcript.json guardado ({len(transcript.utterances)} enunciados)")

    # 5. Curación de muestras de voz si se solicitó
    if curate_samples:
        print("\n[5/5] Curando muestras de voz de alta fidelidad para clonación...")
        curator = VoiceCurator(target_sample_rate=24000, target_lufs=-18.0)
        clean_samples_dir = os.path.join(base_storage_dir, "clean_samples")

        for user_id, intervals in all_speakers_intervals.items():
            if not intervals:
                continue

            audio_info = metadata.audio_files[user_id]
            audio_file_path = os.path.join(session_dir, audio_info.filename)
            participant = participant_map[user_id]

            # Extraer intervalos libres de solapamiento
            clean_intervals = extract_non_overlapping_intervals(
                target_speaker_id=user_id,
                all_speakers_intervals=all_speakers_intervals,
                min_duration=2.0,
                margin_seconds=0.15,
            )

            if not clean_intervals:
                print(f"      • {participant.display_name}: No cuenta con segmentos sin solapamiento suficientes.")
                continue

            res = curator.curate_user_sample(
                user_id=user_id,
                audio_path=audio_file_path,
                clean_intervals=clean_intervals,
                output_dir=clean_samples_dir,
                target_max_duration=60.0,
                min_required_duration=3.0,
            )

            if res:
                print(
                    f"      [OK] {participant.display_name}: {res['duration_seconds']}s guardados en "
                    f"storage/clean_samples/{user_id}/sample_clean_60s.wav"
                )
                try:
                    curator.generate_prompt_and_transcripts(
                        user_id=user_id,
                        output_dir=clean_samples_dir,
                        transcriber=transcriber,
                    )
                except Exception as e:
                    logger.warning(f"Error generando prompt y transcripción para {user_id}: {e}")
            else:
                print(f"      • {participant.display_name}: Audio limpio insuficiente (< 3s).")

    # Liberación explícita de VRAM
    release_gpu_memory()
    print("\n" + "=" * 65)
    print("✨ PROCESAMIENTO COMPLETADO EXITOSAMENTE")
    print("=" * 65)
    return transcript


def cleanup_session_audio(session_dir: str) -> int:
    """
    Elimina los archivos pesados de audio en raw_sessions/<session_id>/audio/
    luego de que la sesión fue completamente transcripta, curada y analizada.
    Conserva transcript.json, session_metadata.json y las muestras de referencia en storage/clean_samples/.
    Retorna la cantidad de bytes liberados.
    """
    audio_dir = os.path.join(session_dir, "audio")
    if not os.path.exists(audio_dir):
        return 0

    purged_bytes = 0
    count = 0
    for filename in os.listdir(audio_dir):
        fp = os.path.join(audio_dir, filename)
        if os.path.isfile(fp) and not filename.startswith("."):
            purged_bytes += os.path.getsize(fp)
            os.remove(fp)
            count += 1

    if count > 0:
        receipt_path = os.path.join(audio_dir, ".purged")
        with open(receipt_path, "w", encoding="utf-8") as f:
            f.write(
                f"Audio purgado exitosamente tras transcripción y perfilado el {datetime.now(timezone.utc).isoformat()}.\n"
                f"Archivos eliminados: {count} ({purged_bytes / (1024**2):.2f} MB liberados de disco).\n"
            )
        print(f"\n[LIMPIEZA DE DISCO] Audio raw purgado: {count} archivos eliminados ({purged_bytes / (1024**2):.2f} MB liberados).")
        print(f"                   Las transcripciones y muestras limpias de referencia (60s) se preservan intactas.")

    return purged_bytes


def profile_session(
    session_dir: str,
    base_storage_dir: str,
    model_name: str = "gemini-flash-latest",
    mock: bool = False,
    target_user_id: Optional[str] = None,
    cleanup_audio: bool = True,
) -> List[UserProfile]:
    """
    Ejecuta el análisis de personalidad y perfilado psicológico con Gemini API
    para los participantes de la sesión y genera/actualiza los perfiles acumulados.
    """
    metadata_file = os.path.join(session_dir, "session_metadata.json")
    transcript_file = os.path.join(session_dir, "transcript.json")

    if not os.path.exists(metadata_file):
        raise FileNotFoundError(f"session_metadata.json no existe en {session_dir}")
    if not os.path.exists(transcript_file):
        raise FileNotFoundError(
            f"transcript.json no existe en {session_dir}. Ejecuta primero: python main.py process --session {os.path.basename(session_dir)}"
        )

    print("\n" + "=" * 65)
    print(f"🧠 PERFILADO PSICOLOGICO Y CONDUCTUAL: {os.path.basename(session_dir)}")
    print("=" * 65)

    with open(metadata_file, "r", encoding="utf-8") as f:
        metadata = SessionMetadata.model_validate_json(f.read())
    with open(transcript_file, "r", encoding="utf-8") as f:
        transcript = SessionTranscript.model_validate_json(f.read())

    user_mgr = UserManager(base_storage_dir)
    threader = DiscourseThreader(user_manager=user_mgr)
    threads = threader.reconstruct_threads(transcript)
    print(f"[1/4] Contexto conversacional reconstruido: {len(threads)} hilos detectados (0 tokens consumidos).")

    profiler = GeminiProfiler(model_name=model_name, mock=mock)
    synthesizer = ProfileSynthesizer(storage_dir=base_storage_dir)
    target_id_resolved = None
    if target_user_id:
        resolved_u = user_mgr.get_user(target_user_id)
        target_id_resolved = resolved_u.user_id if resolved_u else target_user_id

    updated_profiles: List[UserProfile] = []
    for participant in metadata.participants:
        user_id = participant.user_id
        if target_id_resolved and user_id != target_id_resolved:
            continue

        print(f"\n[ANALISIS] Evaluando a {participant.display_name} (@{participant.username})...")

        # 1. Métricas cuantitativas
        metrics = compute_user_metrics(transcript, user_id)
        if metrics.turn_count == 0:
            print(f"      • Sin intervenciones habladas en esta sesión. Omitiendo perfilado profundo.")
            continue

        social_temporal_metrics = compute_social_and_temporal_metrics(transcript, threads, user_id)

        print(f"      • Métricas: {metrics.turn_count} turnos, {metrics.total_words} palabras, "
              f"{metrics.avg_words_per_turn:.1f} pal/turno, cadencia '{metrics.cadence}', "
              f"interrupciones: {metrics.interruption_ratio*100:.1f}%, franja '{social_temporal_metrics.hour_category}'")

        # 2. Inferencia cualitativa / Gemini enriquecida con contexto de hilos
        print(f"      • Ejecutando análisis sociolingüístico y Big Five (modelo: {model_name} | mock={profiler.mock})...")
        evaluation = profiler.analyze_user_session(
            transcript,
            user_id,
            participant.display_name,
            metrics,
            threads=threads,
        )

        # 3. Síntesis acumulada
        profile = synthesizer.synthesize_profile(
            user_id=user_id,
            username=participant.username,
            session_id=metadata.session_id,
            session_metrics=metrics,
            evaluation=evaluation,
            social_temporal_metrics=social_temporal_metrics,
        )
        updated_profiles.append(profile)

        # 4. Reporte amigable en consola
        try:
            bf = profile.big_five
            print(f"      [OK] Perfil sintetizado (Sesión #{profile.total_sessions_analyzed}, {profile.total_speaking_seconds:.1f}s acumulados):")
            print(f"         - Rol en el grupo: {profile.group_role.primary_role}")
            print(f"         - Humor y estilo:  {profile.communication_style.humor_type}")
            if profile.social_dynamics.closest_friends or profile.social_dynamics.teasing_targets:
                c_str = ", ".join(profile.social_dynamics.closest_friends) or "Ninguno aún"
                t_str = ", ".join(profile.social_dynamics.teasing_targets) or "Ninguno aún"
                print(f"         - Dinámica social: Afinidad con: [{c_str}] | Chicanas a: [{t_str}]")
            if profile.group_lore.inside_jokes:
                print(f"         - Lore / Jokes:    {'; '.join(profile.group_lore.inside_jokes[:3])}")
            if profile.emotional_triggers.tilts or profile.emotional_triggers.hyperfocus_topics:
                tilts_s = ", ".join(profile.emotional_triggers.tilts[:2]) or "N/A"
                hyper_s = ", ".join(profile.emotional_triggers.hyperfocus_topics[:2]) or "N/A"
                print(f"         - Disparadores:    Tilts: [{tilts_s}] | Hiperfocos: [{hyper_s}]")
            if profile.temporal_patterns.peak_hours:
                print(f"         - Cronotipo:       {profile.temporal_patterns.cronotype} ({', '.join(profile.temporal_patterns.peak_hours)})")
            if profile.dialect_markers.vocabulary_frequencies:
                top_w = list(profile.dialect_markers.vocabulary_frequencies.items())[:6]
                w_str = ", ".join([f"{w} (x{c})" for w, c in top_w])
                print(f"         - Idiolecto Top:   {w_str}")
            print(f"         - Big Five:")
            print(f"           • Apertura:        {bf.openness.score:.2f} (confianza: {bf.openness.confidence:.2f})")
            print(f"           • Responsabilidad: {bf.conscientiousness.score:.2f} (confianza: {bf.conscientiousness.confidence:.2f})")
            print(f"           • Extraversión:    {bf.extraversion.score:.2f} (confianza: {bf.extraversion.confidence:.2f})")
            print(f"           • Amabilidad:      {bf.agreeableness.score:.2f} (confianza: {bf.agreeableness.confidence:.2f})")
            print(f"           • Neuroticismo:    {bf.neuroticism.score:.2f} (confianza: {bf.neuroticism.confidence:.2f})")
            print(f"         - Jerga rioplatense: {', '.join(profile.dialect_markers.favorite_slang) or 'ninguna'}")
            sample_cite = bf.openness.evidence_quotes[0].quote if bf.openness.evidence_quotes else 'N/A'
            print(f"         - Cita de evidencia: \"{sample_cite}\"")
            print(f"         - Guardado en: storage/profiles/{user_id}/profile.json")
        except Exception:
            pass

    # Limpieza automática del audio raw para ahorrar espacio si está habilitado
    if cleanup_audio:
        cleanup_session_audio(session_dir)

    try:
        print("\n" + "=" * 65)
        print("🎉 PERFILADO COMPLETADO CON EXITO")
        print("=" * 65)
    except Exception:
        pass
    return updated_profiles


def interactive_chat(
    base_storage_dir: str,
    target_user_id: Optional[str] = None,
    model_name: Optional[str] = None,
    backend: str = "auto",
    mock: bool = False,
    single_turn_prompt: Optional[str] = None,
    enable_voice: bool = False,
    play_audio: bool = False,
    interlocutor_id: Optional[str] = None,
) -> None:
    """
    Inicia una sesión interactiva de conversación en consola con el Gemelo Digital de un amigo.
    Opcionalmente sintetiza la voz (TTS) con F5-TTS y la reproduce por altavoces.
    """
    profiles_dir = os.path.join(base_storage_dir, "profiles")
    if not os.path.exists(profiles_dir):
        print(f"❌ Error: No se encontró el directorio de perfiles en {profiles_dir}.")
        print("   Ejecuta primero: python main.py process --session latest --profile")
        return

    profile_files = glob.glob(os.path.join(profiles_dir, "*", "profile.json"))
    if not profile_files:
        print("❌ Error: No hay perfiles guardados. Analiza primero una llamada de Discord.")
        return

    profiles: List[UserProfile] = []
    for pf in profile_files:
        try:
            with open(pf, "r", encoding="utf-8") as f:
                profiles.append(UserProfile.model_validate_json(f.read()))
        except Exception:
            pass

    if not profiles:
        print("❌ Error: No se pudieron cargar los perfiles existentes.")
        return

    selected_profile: Optional[UserProfile] = None

    if target_user_id:
        user_mgr = UserManager(base_storage_dir)
        selected_profile = user_mgr.get_user(target_user_id)
        if not selected_profile:
            print(f"❌ No se encontró un perfil para el usuario '{target_user_id}'.")
            return
    elif len(profiles) == 1 or single_turn_prompt:
        selected_profile = profiles[0]
    else:
        print("\n" + "=" * 65)
        print("👥 SELECCIONA UN GEMELO DIGITAL PARA CONVERSAR:")
        print("=" * 65)
        for idx, p in enumerate(profiles, start=1):
            print(f"[{idx}] {p.username} (ID: {p.user_id})")
            print(f"    Rol: {p.group_role.primary_role} | {p.total_sessions_analyzed} llamadas ({p.total_speaking_seconds:.1f}s)")
        print("-" * 65)
        try:
            choice_str = input("Elige un número: ").strip()
            choice_idx = int(choice_str) - 1
            if 0 <= choice_idx < len(profiles):
                selected_profile = profiles[choice_idx]
            else:
                print("Opción inválida. Seleccionando el primero por defecto.")
                selected_profile = profiles[0]
        except Exception:
            selected_profile = profiles[0]

    interlocutor: Optional[UserProfile] = None
    if interlocutor_id:
        interlocutor = UserManager(base_storage_dir).get_user(interlocutor_id)
        if not interlocutor:
            print(f"⚠️ No se encontró el perfil de '{interlocutor_id}'; el gemelo te tratará como un amigo genérico.")

    # El gemelo carga solo el corpus de sus llamadas: ejemplos representativos + recuperación por turno
    chat = DigitalTwinChat(
        profile=selected_profile,
        base_storage_dir=base_storage_dir,
        model_name=model_name,
        backend=backend,
        mock=mock,
        interlocutor=interlocutor,
    )

    cloner = None
    if enable_voice:
        try:
            cloner = get_voice_cloner(mock=mock)
        except Exception as e:
            print(f"⚠️ No se pudo inicializar el clonador de voz: {e}")

    comm = selected_profile.communication_style
    llama_ok = chat.llama_client.is_available()
    llama_status = "✅ Lista (Groq LLaMA 3.3)" if llama_ok else "⏳ Inactiva (Falta GROQ_API_KEY en .env)"
    print("\n" + "=" * 65)
    print(f"🤖 GEMELO DIGITAL: {selected_profile.username} (@{selected_profile.user_id})")
    print("=" * 65)
    print(f"🎭 Rol en el grupo:    {selected_profile.group_role.primary_role}")
    print(f"💬 Estilo de humor:    {comm.humor_type}")
    print(f"⏱️  Cadencia y turno:   {comm.cadence} (~{comm.avg_words_per_turn:.0f} palabras/turno)")
    print(f"🇺🇾 Modismos preferidos: {', '.join(selected_profile.dialect_markers.favorite_slang) or 'ninguno registrado'}")
    print(f"🔥 Temperatura modelo: {chat.temperature} (calibrada por Big Five)")
    print(f"🧠 Motor principal:     {chat.backend.upper()} ({chat.model_name})")
    print(f"🦙 Respaldo LLaMA:      {llama_status}")
    print(f"🎙️ Clonación de voz:  {'ACTIVA (F5-TTS)' if cloner else 'Desactivada'}")
    if play_audio and cloner:
        print("🔊 Reproducción audio: ACTIVA (Altavoces)")
    print("-" * 65)
    print("Escribe tu mensaje y presiona Enter. (Escribe 'salir' para terminar).")
    print("=" * 65 + "\n")

    def _speak_reply(text_reply: str) -> None:
        if cloner:
            try:
                out_wav = cloner.clone_for_user(
                    user_id=selected_profile.user_id,
                    target_text=text_reply,
                    base_storage_dir=base_storage_dir,
                )
                print(f"   🔊 [Audio clonado: {out_wav}]")
                if play_audio:
                    play_audio_file(out_wav)
            except Exception as e:
                print(f"   ⚠️ [Error en síntesis de voz: {e}]")

    if single_turn_prompt:
        print(f"Tú: {single_turn_prompt}")
        reply = chat.send_message(single_turn_prompt)
        print(f"{selected_profile.username}: {reply}\n")
        _speak_reply(reply)
        if cloner:
            release_tts_gpu_memory()
        return

    while True:
        try:
            user_msg = input("Tú: ").strip()
            if not user_msg:
                continue
            if user_msg.lower() in ["salir", "exit", "quit", "chau"]:
                farewell = "¡Nos vemos, bo! Cuidate."
                print(f"\n{selected_profile.username}: {farewell}\n")
                _speak_reply(farewell)
                break

            reply = chat.send_message(user_msg)
            print(f"\n{selected_profile.username}: {reply}\n")
            _speak_reply(reply)
        except (KeyboardInterrupt, EOFError):
            print(f"\n\n{selected_profile.username}: ¡Chau che, nos vemos!\n")
            break

    if cloner:
        release_tts_gpu_memory()


def synthesize_user_voice(
    user_id: str,
    text: str,
    base_storage_dir: str,
    output_path: Optional[str] = None,
    mock: bool = False,
    play: bool = False,
) -> str:
    """
    Sintetiza cualquier texto con la voz curada de un amigo utilizando F5-TTS en la GPU.
    """
    user_mgr = UserManager(base_storage_dir)
    user = user_mgr.get_user(user_id)
    if not user:
        print(f"❌ Error: No se encontró un usuario registrado para '{user_id}'.")
        return ""

    target_id = user.user_id
    target_name = user.display_name or user.username
    print("\n" + "=" * 65)
    print(f"🎙️ SINTETIZADOR DE VOZ CLONADA (ZERO-SHOT): {target_name} (@{user.username})")
    print("=" * 65)
    cloner = get_voice_cloner(mock=mock)
    try:
        out_wav = cloner.clone_for_user(
            user_id=target_id,
            target_text=text,
            base_storage_dir=base_storage_dir,
            output_path=output_path,
        )
        print(f"✅ Audio sintetizado con éxito: {out_wav}")
        if play:
            print("▶️ Reproduciendo por los altavoces...")
            play_audio_file(out_wav)
        return out_wav
    finally:
        release_tts_gpu_memory()


def watch_sessions(
    base_storage_dir: str,
    interval: int = 15,
    profile: bool = True,
    delete_audio: bool = True,
    model_size: str = "medium",
) -> None:
    """
    Monitorea de forma continua storage/raw_sessions/ y procesa automáticamente
    las nuevas llamadas finalizadas de Discord, transcribiéndolas, actualizando los
    perfiles longitudinales y eliminando los audios pesados para no ocupar disco.
    """
    raw_sessions_dir = os.path.join(base_storage_dir, "raw_sessions")
    if not os.path.exists(raw_sessions_dir):
        os.makedirs(raw_sessions_dir, exist_ok=True)

    log = setup_logging(base_storage_dir)

    log.info("=" * 65)
    log.info("👀 MODO VIGILANTE AUTÓNOMO (WATCHER) INICIADO")
    log.info(f"📁 Monitoreando directorio:  {raw_sessions_dir}")
    log.info(f"⏱️  Intervalo de sondeo:     {interval}s (respaldo)")
    log.info("⚡ Señalización rápida:     UDP 127.0.0.1:5056 (despertar instantáneo 0 ms)")
    log.info(f"🧠 Perfilado Gemini:        {'ACTIVO' if profile else 'Desactivado'}")
    log.info(f"🧹 Limpieza de disco:       {'ACTIVA (audio purgado tras perfilar)' if delete_audio else 'Desactivada'}")
    log.info(f"🎙️ Modelo STT:              faster-whisper ({model_size})")
    log.info("=" * 65)
    log.info("El sistema procesará automáticamente cualquier llamada apenas termine.")
    log.info("Presiona Ctrl+C en cualquier momento para detener el vigilante.\n")

    # Evitar múltiples instancias concurrentes del vigilante compitiendo por la GPU
    lock_file = os.path.join(base_storage_dir, ".watcher.pid")
    if os.path.exists(lock_file):
        try:
            with open(lock_file, "r") as lf:
                old_pid = int(lf.read().strip())
            import psutil
            if psutil.pid_exists(old_pid):
                log.warning(f"⚠️ [VIGILANTE] Ya hay una instancia activa (PID {old_pid}). Abortando para no duplicar uso de GPU.")
                return
        except Exception:
            pass

    try:
        with open(lock_file, "w") as lf:
            lf.write(str(os.getpid()))
    except Exception:
        pass

    signal_listener = WatcherSignalListener()

    try:
        while True:
            try:
                # Comprobar si corresponde generar el backup diario de perfiles
                create_daily_backup(base_storage_dir)

                # Reconciliar sesiones huérfanas, interrumpidas o abortadas (omitiendo grabaciones en vivo)
                try:
                    reconcile_orphan_sessions(base_storage_dir, skip_active=True)
                except Exception as rec_err:
                    log.warning(f"Aviso al reconciliar sesiones: {rec_err}")

                candidates = sorted(glob.glob(os.path.join(raw_sessions_dir, "*")))
                for session_dir in candidates:
                    if not os.path.isdir(session_dir):
                        continue
                    # Si la llamada se está grabando activamente en vivo, no procesar aún
                    if is_session_active(session_dir):
                        continue
                    meta_file = os.path.join(session_dir, "session_metadata.json")
                    if not os.path.exists(meta_file):
                        continue

                    transcript_file = os.path.join(session_dir, "transcript.json")
                    audio_dir = os.path.join(session_dir, "audio")
                    purged_file = os.path.join(audio_dir, ".purged")
                    failed_file = os.path.join(audio_dir, ".failed")

                    # Verificar si tiene audio pendiente y no fue purgada ni está en cuarentena
                    if os.path.exists(audio_dir) and not os.path.exists(purged_file) and not os.path.exists(failed_file):
                        try:
                            with open(meta_file, "r", encoding="utf-8") as f:
                                meta = json.load(f)
                            if not meta.get("ended_at"):
                                continue  # Llamada aún en curso en Discord
                        except Exception:
                            continue

                        session_id = os.path.basename(session_dir)
                        log.info(f"\n🔔 [NUEVA LLAMADA DETECTADA: {session_id}]")

                        def _set_live_status(stage: str, task: str, pct: int):
                            try:
                                sf = os.path.join(base_storage_dir, ".pipeline_status.json")
                                with open(sf, "w", encoding="utf-8") as f:
                                    json.dump({
                                        "is_running": True,
                                        "session_id": session_id,
                                        "stage": stage,
                                        "current_task": task,
                                        "progress_percent": pct,
                                        "timestamp": time.time(),
                                        "trigger": "watcher"
                                    }, f)
                            except Exception:
                                pass

                        def _clear_live_status():
                            try:
                                sf = os.path.join(base_storage_dir, ".pipeline_status.json")
                                if os.path.exists(sf):
                                    os.remove(sf)
                            except Exception:
                                pass

                        try:
                            _set_live_status("vad", f"Detectando voz y solapamientos en {session_id}...", 25)
                            if not os.path.exists(transcript_file):
                                _set_live_status("stt", f"Transcribiendo {session_id} con faster-whisper (CUDA)...", 50)
                                process_session(
                                    session_dir=session_dir,
                                    model_size=model_size,
                                    curate_samples=True,
                                    base_storage_dir=base_storage_dir,
                                )
                            if profile:
                                _set_live_status("profiling", f"Sintetizando perfiles y Big Five con Gemini...", 80)
                                profile_session(
                                    session_dir=session_dir,
                                    base_storage_dir=base_storage_dir,
                                    cleanup_audio=delete_audio,
                                )
                            elif delete_audio:
                                cleanup_session_audio(session_dir)

                            # Ejecutar backup de seguridad tras actualizar perfiles
                            create_daily_backup(base_storage_dir)

                            # Sincronizar perfiles y sesiones actualizadas hacia SQLite
                            _set_live_status("sync", "Sincronizando perfiles y métricas hacia SQLite...", 95)
                            try:
                                sync_all(base_storage_dir)
                            except Exception as sync_err:
                                log.warning(f"Aviso al sincronizar SQLite: {sync_err}")

                            log.info(f"✅ [LLAMADA {session_id} COMPLETADA - AUDIO PURGADO]\n")
                            _clear_live_status()

                        except Exception as proc_err:
                            tb = traceback.format_exc()
                            fail_receipt = os.path.join(audio_dir, ".failed")
                            try:
                                with open(fail_receipt, "w", encoding="utf-8") as ff:
                                    ff.write(f"Timestamp: {datetime.now(timezone.utc).isoformat()}\n")
                                    ff.write(f"Error: {proc_err}\n\n")
                                    ff.write(tb)
                            except Exception:
                                pass
                            log.error(f"🚨 [CUARENTENA] Sesión {session_id} falló durante el procesamiento. Apartada con marca .failed: {proc_err}")

                # Esperar semáforo UDP instantáneo de nuevo audio o timeout de respaldo
                signal_payload = signal_listener.wait_for_signal(timeout=interval)
                if signal_payload:
                    sid = signal_payload.get("sessionId", "nueva")
                    log.info(f"⚡ [SEÑAL INSTANTÁNEA] Audio guardado para sesión '{sid}'. Despertando Watcher de inmediato (0 ms).")
            except (KeyboardInterrupt, EOFError):
                raise
            except Exception as e:
                log.warning(f"⚠️ Error en ciclo de vigilancia: {e}")
                time.sleep(min(5, interval))
    except (KeyboardInterrupt, EOFError):
        log.info("\n🛑 Vigilante detenido por el usuario.\n")
    finally:
        signal_listener.close()
        if os.path.exists(lock_file):
            try:
                with open(lock_file, "r") as lf:
                    if int(lf.read().strip()) == os.getpid():
                        os.remove(lock_file)
            except Exception:
                pass
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            except Exception:
                pass


def handle_user_command(args, base_storage_dir: str):
    """Maneja las operaciones del subcomando user (list, create, show, update)."""
    user_mgr = UserManager(base_storage_dir)

    if args.user_action == "list":
        users = user_mgr.list_users()
        if not users:
            print("\n📭 No hay usuarios registrados en storage/profiles/.")
            print("   Crea uno con: python main.py user create --user-id <id> --username <name>")
            return

        print("\n" + "=" * 95)
        print("👥 USUARIOS Y PERFILES REGISTRADOS")
        print("=" * 95)
        print(f"{'ID':<20} | {'USERNAME':<15} | {'APODO / DISPLAY':<18} | {'ROL':<18} | {'VOZ'}")
        print("-" * 95)
        for u in users:
            disp = u.display_name or "-"
            role = u.group_role.primary_role[:17]
            has_voice = "✅ Muestra lista" if user_mgr.has_clean_sample(u.user_id) else "⏳ Pendiente"
            print(f"{u.user_id:<20} | {u.username:<15} | {disp:<18} | {role:<18} | {has_voice}")
            if u.nicknames:
                print(f"   └─ Apodos: {', '.join(u.nicknames)}")
            if u.notes:
                print(f"   └─ Notas:  {', '.join(u.notes)}")
        print("=" * 95 + "\n")

    elif args.user_action == "create":
        nicks = [n.strip() for n in args.nicknames.split(",") if n.strip()] if args.nicknames else []
        notes = [n.strip() for n in args.notes.split(",") if n.strip()] if args.notes else []
        profile = user_mgr.create_user(
            user_id=args.user_id,
            username=args.username,
            display_name=args.display_name,
            nicknames=nicks,
            notes=notes,
            primary_role=args.role,
            humor_type=args.humor,
        )
        print(f"\n✅ Usuario '{profile.username}' (@{profile.user_id}) registrado con éxito.")
        if profile.display_name:
            print(f"   • Nombre visible: {profile.display_name}")
        if profile.nicknames:
            print(f"   • Apodos: {', '.join(profile.nicknames)}")
        if profile.notes:
            print(f"   • Notas: {', '.join(profile.notes)}")
        print(f"   • Perfil guardado en: storage/profiles/{profile.user_id}/profile.json\n")

    elif args.user_action == "show":
        user = user_mgr.get_user(args.user_id)
        if not user:
            print(f"\n❌ Usuario '{args.user_id}' no encontrado.")
            return

        print("\n" + "=" * 65)
        print(f"👤 FICHA DE USUARIO: {user.display_name or user.username} (@{user.username})")
        print("=" * 65)
        print(f"ID Discord:          {user.user_id}")
        print(f"Display Name:        {user.display_name or '-'}")
        print(f"Apodos conocidos:    {', '.join(user.nicknames) if user.nicknames else 'Ninguno'}")
        print(f"Sesiones analizadas: {user.total_sessions_analyzed}")
        print(f"Tiempo hablado:      {user.total_speaking_seconds:.1f}s")
        print(f"Rol en el grupo:     {user.group_role.primary_role} - {user.group_role.description}")
        print(f"Estilo de humor:     {user.communication_style.humor_type}")
        print(f"Muestra de voz:      {'✅ Curada y lista' if user_mgr.has_clean_sample(user.user_id) else '⏳ Sin muestra limpia aún'}")
        if user.notes:
            print(f"\nNotas contextuales:")
            for note in user.notes:
                print(f"   • {note}")
        print(f"\nBig Five:")
        print(f"   • Apertura:        {user.big_five.openness.score:.2f} (conf: {user.big_five.openness.confidence:.2f})")
        print(f"   • Responsabilidad: {user.big_five.conscientiousness.score:.2f} (conf: {user.big_five.conscientiousness.confidence:.2f})")
        print(f"   • Extraversión:    {user.big_five.extraversion.score:.2f} (conf: {user.big_five.extraversion.confidence:.2f})")
        print(f"   • Amabilidad:      {user.big_five.agreeableness.score:.2f} (conf: {user.big_five.agreeableness.confidence:.2f})")
        print(f"   • Neuroticismo:    {user.big_five.neuroticism.score:.2f} (conf: {user.big_five.neuroticism.confidence:.2f})")

        if user.social_dynamics.closest_friends or user.social_dynamics.teasing_targets:
            print(f"\nDinámica Social y Vínculos:")
            if user.social_dynamics.closest_friends:
                print(f"   • Amigos cercanos:    {', '.join(user.social_dynamics.closest_friends)}")
            if user.social_dynamics.teasing_targets:
                print(f"   • Blanco de chicanas: {', '.join(user.social_dynamics.teasing_targets)}")
        if user.group_lore.inside_jokes or user.group_lore.external_entities:
            print(f"\nLore y Códigos de Grupo:")
            if user.group_lore.inside_jokes:
                print(f"   • Inside jokes:       {'; '.join(user.group_lore.inside_jokes)}")
            if user.group_lore.external_entities:
                print(f"   • Entidades clave:    {', '.join(user.group_lore.external_entities)}")
        if user.emotional_triggers.tilts or user.emotional_triggers.hyperfocus_topics:
            print(f"\nDisparadores Emocionales:")
            if user.emotional_triggers.tilts:
                print(f"   • Tilts / Quejas:     {', '.join(user.emotional_triggers.tilts)}")
            if user.emotional_triggers.hyperfocus_topics:
                print(f"   • Hiperfocos:         {', '.join(user.emotional_triggers.hyperfocus_topics)}")
        if user.activity_initiative.typical_proposals or user.activity_initiative.initiative_level != "neutro":
            print(f"\nIniciativa en Actividades:")
            print(f"   • Rol operativo:      {user.activity_initiative.initiative_level}")
            if user.activity_initiative.typical_proposals:
                print(f"   • Propuestas:         {', '.join(user.activity_initiative.typical_proposals)}")
        if user.temporal_patterns.peak_hours or user.temporal_patterns.cronotype:
            print(f"\nPatrones Temporales:")
            print(f"   • Cronotipo:          {user.temporal_patterns.cronotype}")
            if user.temporal_patterns.peak_hours:
                print(f"   • Horas pico:         {', '.join(user.temporal_patterns.peak_hours)}")
        print("=" * 65 + "\n")

    elif args.user_action == "update":
        nicks = [n.strip() for n in args.nicknames.split(",") if n.strip()] if args.nicknames else None
        notes = [n.strip() for n in args.notes.split(",") if n.strip()] if args.notes else None
        add_nicks = [n.strip() for n in args.add_nicknames.split(",") if n.strip()] if getattr(args, "add_nicknames", None) else None
        add_notes = [n.strip() for n in args.add_notes.split(",") if n.strip()] if getattr(args, "add_notes", None) else None
        profile = user_mgr.update_user(
            user_id=args.user_id,
            display_name=args.display_name,
            nicknames=nicks,
            notes=notes,
            add_nicknames=add_nicks,
            add_notes=add_notes,
            primary_role=args.role,
            humor_type=args.humor,
        )
        print(f"\n✅ Usuario '{profile.username}' (@{profile.user_id}) actualizado con éxito.")
        if profile.display_name:
            print(f"   • Nombre visible: {profile.display_name}")
        if profile.nicknames:
            print(f"   • Apodos: {', '.join(profile.nicknames)}")
        if profile.notes:
            print(f"   • Notas: {', '.join(profile.notes)}")
        print()

    elif args.user_action in ("vocab", "words", "dictionary"):
        display_user_vocabulary(
            user_mgr=user_mgr,
            user_id=getattr(args, "user_id", None),
            top=getattr(args, "top", 30),
            filter_stopwords=getattr(args, "filter_stopwords", False),
        )


def display_user_vocabulary(
    user_mgr: UserManager,
    user_id: Optional[str] = None,
    top: int = 30,
    filter_stopwords: bool = False,
):
    """Muestra el ranking de palabras más usadas para uno o todos los usuarios."""
    if user_id:
        user = user_mgr.get_user(user_id)
        if not user:
            print(f"\n❌ Usuario '{user_id}' no encontrado.")
            return
        target_users = [user]
    else:
        target_users = user_mgr.list_users()

    # Filtrar usuarios que tengan palabras en su diccionario
    active_users = [
        u for u in target_users
        if u and getattr(u.dialect_markers, "vocabulary_frequencies", {})
    ]

    if not active_users:
        print("\n📭 No hay usuarios con diccionarios de palabras generados aún.")
        return

    filter_label = " (filtrando conectores/stopwords)" if filter_stopwords else ""
    for user in active_users:
        words = user_mgr.get_top_vocabulary(user.user_id, top=top, filter_stopwords=filter_stopwords)
        total_unique = len(getattr(user.dialect_markers, "vocabulary_frequencies", {}) or {})
        total_tokens = sum((getattr(user.dialect_markers, "vocabulary_frequencies", {}) or {}).values())

        name = user.display_name or user.username
        print("\n" + "=" * 70)
        print(f"📖 DICCIONARIO LÉXICO: {name} (@{user.username})")
        print(f"   • Palabras únicas: {total_unique} | Total palabras habladas: {total_tokens}")
        print(f"   • Top {len(words)} palabras más frecuentes{filter_label}:")
        print("=" * 70)

        if not words:
            print("   (No hay palabras para mostrar con los filtros aplicados)")
            print("=" * 70)
            continue

        half = (len(words) + 1) // 2
        col1 = words[:half]
        col2 = words[half:]

        print(f"{'#':<4} {'PALABRA':<18} {'CANT':<6} │ {'#':<4} {'PALABRA':<18} {'CANT':<6}")
        print("-" * 70)
        for i in range(half):
            rank1 = i + 1
            w1, c1 = col1[i]
            str_col1 = f"{rank1:<4} {w1:<18} {c1:<6}"

            if i < len(col2):
                rank2 = half + i + 1
                w2, c2 = col2[i]
                str_col2 = f"│ {rank2:<4} {w2:<18} {c2:<6}"
            else:
                str_col2 = "│"
            print(f"{str_col1} {str_col2}")
        print("=" * 70)
    print()


def handle_context_command(args, base_storage_dir: str):
    """Maneja el subcomando context para reconstruir y mostrar hilos conversacionales."""
    session_path = resolve_session_path(args.session, base_storage_dir)
    transcript_file = os.path.join(session_path, "transcript.json")
    if not os.path.exists(transcript_file):
        raise FileNotFoundError(
            f"transcript.json no existe en {session_path}. Procesa primero la sesión con: python main.py process --session {os.path.basename(session_path)}"
        )

    with open(transcript_file, "r", encoding="utf-8") as f:
        transcript = SessionTranscript.model_validate_json(f.read())

    user_mgr = UserManager(base_storage_dir)
    threader = DiscourseThreader(user_manager=user_mgr, max_gap_seconds=args.max_gap)
    threads = threader.reconstruct_threads(transcript)

    print("\n" + "=" * 70)
    print(f"🧵 RECONSTRUCCION DE CONTEXTO Y DISCURSO: {os.path.basename(session_path)}")
    print(f"   Total de enunciados: {len(transcript.utterances)} | Hilos detectados: {len(threads)}")
    print("=" * 70 + "\n")

    for thread in threads:
        print(thread.format_tree())
        print()


def main():
    parser = argparse.ArgumentParser(description="Orquestador STT, Curador de Voz y Gemelo Digital")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcomando: process
    process_parser = subparsers.add_parser("process", help="Procesa una sesión grabada (STT + Curación)")
    process_parser.add_argument(
        "--session",
        type=str,
        default="latest",
        help="ID de la sesión (ej. 2026-09-25_00-00-18) o 'latest'",
    )
    process_parser.add_argument(
        "--model-size",
        type=str,
        default="medium",
        choices=["tiny", "base", "small", "medium", "large-v3", "turbo"],
        help="Tamaño del modelo faster-whisper (por defecto: medium para equilibrio óptimo)",
    )
    process_parser.add_argument(
        "--no-clean-samples",
        action="store_true",
        help="Omite la extracción de muestras limpias para clonación de voz",
    )
    process_parser.add_argument(
        "--profile",
        action="store_true",
        help="Ejecuta automáticamente el perfilado de personalidad luego de la transcripción",
    )
    process_parser.add_argument(
        "--delete-audio",
        action="store_true",
        help="Elimina los audios pesados luego de transcribir y curar las muestras",
    )
    process_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: process-all (atajo directo para procesar todas las sesiones)
    process_all_parser = subparsers.add_parser("process-all", help="Procesa, transcribe y perfila en lote TODAS las sesiones grabadas acumuladas")
    process_all_parser.add_argument(
        "--model-size",
        type=str,
        default="medium",
        choices=["tiny", "base", "small", "medium", "large-v3", "turbo"],
        help="Tamaño del modelo faster-whisper (por defecto: medium)",
    )
    process_all_parser.add_argument(
        "--no-clean-samples",
        action="store_true",
        help="Omite la extracción de muestras limpias para clonación de voz",
    )
    process_all_parser.add_argument(
        "--no-profile",
        action="store_true",
        help="Omite el perfilado psicológico con Gemini/LLaMA",
    )
    process_all_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Conserva los audios pesados en lugar de eliminarlos tras el perfilado",
    )
    process_all_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: profile
    profile_parser = subparsers.add_parser("profile", help="Analiza y perfila psicológicamente una sesión ya procesada")
    profile_parser.add_argument(
        "--session",
        type=str,
        default="latest",
        help="ID de la sesión (ej. 2026-09-25_00-00-18) o 'latest'",
    )
    profile_parser.add_argument(
        "--model",
        type=str,
        default="gemini-flash-latest",
        help="Modelo de Gemini a utilizar (ej. gemini-flash-latest, gemini-2.5-flash)",
    )
    profile_parser.add_argument(
        "--user-id",
        type=str,
        default=None,
        help="Filtra el análisis para un usuario específico de Discord",
    )
    profile_parser.add_argument(
        "--mock",
        action="store_true",
        help="Fuerza el modo mock local/offline sin consumir cuota de API de Gemini",
    )
    profile_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Conserva los archivos de audio en disco en lugar de eliminarlos tras el análisis",
    )
    profile_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: chat
    chat_parser = subparsers.add_parser("chat", help="Inicia un chat interactivo con el Gemelo Digital de un amigo")
    chat_parser.add_argument(
        "--user-id",
        type=str,
        default=None,
        help="ID o nombre de usuario de Discord a emular (ej. 123456789012345678 o usuario_ejemplo)",
    )
    chat_parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="Modelo de Gemini o LLaMA para el chat (por defecto GEMINI_MODEL del .env; ej. gemini-2.5-flash o llama-3.3-70b-versatile)",
    )
    chat_parser.add_argument(
        "--as",
        dest="interlocutor",
        type=str,
        default=None,
        help="Quién le habla al gemelo (ID o username registrado), para que adapte el trato y la confianza",
    )
    chat_parser.add_argument(
        "--backend",
        type=str,
        choices=["auto", "gemini", "llama"],
        default="auto",
        help="Motor de IA ('gemini', 'llama' o 'auto' con fallback transparente a LLaMA)",
    )
    chat_parser.add_argument(
        "--mock",
        action="store_true",
        help="Fuerza el modo mock local para pruebas sin conexión",
    )
    chat_parser.add_argument(
        "--prompt",
        type=str,
        default=None,
        help="Mensaje único para ejecución directa no interactiva",
    )
    chat_parser.add_argument(
        "--voice",
        action="store_true",
        help="Activa la síntesis de voz (TTS) para cada respuesta del Gemelo Digital",
    )
    chat_parser.add_argument(
        "--play",
        action="store_true",
        help="Reproduce automáticamente por altavoces el audio sintetizado",
    )
    chat_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: tts
    tts_parser = subparsers.add_parser("tts", help="Sintetiza cualquier texto con la voz clonada de un amigo")
    tts_parser.add_argument(
        "--user-id",
        type=str,
        required=True,
        help="ID o nombre de usuario de Discord a emular (ej. 123456789012345678 o usuario_ejemplo)",
    )
    tts_parser.add_argument(
        "--text",
        type=str,
        required=True,
        help="Texto a sintetizar con la voz clonada",
    )
    tts_parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Ruta personalizada para guardar el archivo WAV sintetizado",
    )
    tts_parser.add_argument(
        "--play",
        action="store_true",
        help="Reproduce el audio generado por los altavoces de inmediato",
    )
    tts_parser.add_argument(
        "--mock",
        action="store_true",
        help="Fuerza el modo mock local para pruebas rápidas sin ocupar la GPU",
    )
    tts_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: watch
    watch_parser = subparsers.add_parser("watch", help="Vigilante autónomo: detecta y procesa llamadas nuevas en segundo plano")
    watch_parser.add_argument(
        "--interval",
        type=int,
        default=15,
        help="Intervalo en segundos entre comprobaciones (por defecto: 15s)",
    )
    watch_parser.add_argument(
        "--no-profile",
        action="store_true",
        help="Desactiva el perfilado automático con Gemini",
    )
    watch_parser.add_argument(
        "--keep-audio",
        action="store_true",
        help="Conserva los audios pesados en lugar de eliminarlos tras el perfilado",
    )
    watch_parser.add_argument(
        "--model-size",
        type=str,
        default="medium",
        choices=["tiny", "base", "small", "medium", "large-v3", "turbo"],
        help="Modelo de faster-whisper",
    )
    watch_parser.add_argument(
        "--storage-dir",
        type=str,
        default="",
        help="Ruta base del directorio de almacenamiento",
    )

    # Subcomando: user
    user_parser = subparsers.add_parser("user", help="Gestión de usuarios y perfiles (crear, listar, editar apodos y notas)")
    user_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")
    user_subparsers = user_parser.add_subparsers(dest="user_action", required=True)

    # user list
    user_list_parser = user_subparsers.add_parser("list", help="Lista todos los usuarios registrados y su estado")
    user_list_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    # user create
    user_create_parser = user_subparsers.add_parser("create", help="Registra un nuevo usuario para análisis y gemelo digital")
    user_create_parser.add_argument("--user-id", type=str, required=True, help="ID único de usuario de Discord")
    user_create_parser.add_argument("--username", type=str, required=True, help="Nombre de usuario de Discord")
    user_create_parser.add_argument("--display-name", type=str, default=None, help="Apodo o nombre visible habitual")
    user_create_parser.add_argument("--nicknames", type=str, default="", help="Apodos separados por coma (ej. 'cabeza,kev')")
    user_create_parser.add_argument("--notes", type=str, default="", help="Notas personales separadas por coma (ej. 'juega jungla, hincha de Peñarol')")
    user_create_parser.add_argument("--role", type=str, default=None, help="Rol arquetípico inicial en el grupo")
    user_create_parser.add_argument("--humor", type=str, default=None, help="Estilo o tipo de humor")
    user_create_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    # user show
    user_show_parser = user_subparsers.add_parser("show", help="Muestra la ficha técnica detallada de un usuario")
    user_show_parser.add_argument("--user-id", type=str, required=True, help="ID, username, display_name o apodo del usuario")
    user_show_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    # user update
    user_update_parser = user_subparsers.add_parser("update", help="Actualiza datos, apodos y notas de un usuario")
    user_update_parser.add_argument("--user-id", type=str, required=True, help="ID, username, display_name o apodo del usuario")
    user_update_parser.add_argument("--display-name", type=str, default=None, help="Nuevo nombre o apodo visible")
    user_update_parser.add_argument("--nicknames", type=str, default=None, help="Reemplaza todos los apodos (separados por coma)")
    user_update_parser.add_argument("--notes", type=str, default=None, help="Reemplaza todas las notas (separadas por coma)")
    user_update_parser.add_argument("--add-nicknames", type=str, default=None, help="Suma nuevos apodos a los existentes (separados por coma)")
    user_update_parser.add_argument("--add-notes", type=str, default=None, help="Suma nuevas notas a las existentes (separadas por coma)")
    user_update_parser.add_argument("--role", type=str, default=None, help="Nuevo rol en el grupo")
    user_update_parser.add_argument("--humor", type=str, default=None, help="Nuevo estilo de humor")
    user_update_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    # user vocab / dictionary
    user_vocab_parser = user_subparsers.add_parser("vocab", aliases=["words", "dictionary"], help="Muestra las palabras más frecuentes del diccionario léxico de los usuarios")
    user_vocab_parser.add_argument("--user-id", type=str, default=None, help="ID, username o apodo del usuario (si se omite, muestra todos)")
    user_vocab_parser.add_argument("--top", type=int, default=30, help="Cantidad de palabras más usadas a mostrar (por defecto 30)")
    user_vocab_parser.add_argument("--filter-stopwords", action="store_true", default=False, help="Filtra conectores y artículos comunes para ver palabras clave")
    user_vocab_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    # Subcomando: context
    context_parser = subparsers.add_parser("context", help="Reconstruye y visualiza hilos conversacionales y árboles de respuesta (0 tokens)")
    context_parser.add_argument("--session", type=str, default="latest", help="ID de la sesión (ej. 2026-09-25_00-00-18) o 'latest'")
    context_parser.add_argument("--tree", action="store_true", default=True, help="Muestra el árbol discursivo jerárquico de cada hilo")
    context_parser.add_argument("--max-gap", type=float, default=10.0, help="Ventana máxima de tiempo en segundos para asociar respuestas")
    context_parser.add_argument("--storage-dir", type=str, default="", help="Ruta base del directorio de almacenamiento")

    args = parser.parse_args()

    base_storage = getattr(args, "storage_dir", "")
    if not base_storage:
        base_storage = os.path.abspath(os.path.join(CURRENT_DIR, "..", "..", "storage"))

    if args.command in ("process", "process-all"):
        try:
            reconcile_orphan_sessions(base_storage)
        except Exception as e:
            print(f"⚠️ Aviso al reconciliar sesiones huérfanas: {e}")

        if args.command == "process-all":
            args.session = "all"
            args.profile = not getattr(args, "no_profile", False)
            args.delete_audio = not getattr(args, "keep_audio", False)

        if args.session == "all":
            raw_sessions_dir = os.path.join(base_storage, "raw_sessions")
            candidates = sorted(glob.glob(os.path.join(raw_sessions_dir, "*")))
            target_sessions = [
                d for d in candidates
                if os.path.isdir(d) and os.path.exists(os.path.join(d, "session_metadata.json"))
            ]
            if not target_sessions:
                print(f"❌ No se encontraron sesiones grabadas en {raw_sessions_dir}.")
                return
            print(f"🚀 Procesando {len(target_sessions)} sesiones acumuladas en lote...")
            for s_path in target_sessions:
                s_id = os.path.basename(s_path)
                t_file = os.path.join(s_path, "transcript.json")
                a_dir = os.path.join(s_path, "audio")
                p_file = os.path.join(a_dir, ".purged")
                if not os.path.exists(t_file) or (os.path.exists(a_dir) and not os.path.exists(p_file)):
                    print(f"\n▶️ [Procesando sesión: {s_id}]")
                    if not os.path.exists(t_file):
                        process_session(
                            session_dir=s_path,
                            model_size=args.model_size,
                            curate_samples=not args.no_clean_samples,
                            base_storage_dir=base_storage,
                        )
                    if args.profile:
                        profile_session(
                            session_dir=s_path,
                            base_storage_dir=base_storage,
                            cleanup_audio=args.delete_audio,
                        )
                    elif args.delete_audio:
                        cleanup_session_audio(s_path)
            print("\n🎉 Todas las sesiones pendientes han sido procesadas.")
        else:
            session_path = resolve_session_path(args.session, base_storage)
            process_session(
                session_dir=session_path,
                model_size=args.model_size,
                curate_samples=not args.no_clean_samples,
                base_storage_dir=base_storage,
            )
            if args.profile:
                profile_session(
                    session_dir=session_path,
                    base_storage_dir=base_storage,
                    cleanup_audio=args.delete_audio,
                )
            elif args.delete_audio:
                cleanup_session_audio(session_path)

        try:
            sync_all(base_storage)
        except Exception as e:
            print(f"⚠️ Aviso al sincronizar base de datos SQLite: {e}")

    elif args.command == "profile":
        session_path = resolve_session_path(args.session, base_storage)
        profile_session(
            session_dir=session_path,
            base_storage_dir=base_storage,
            model_name=args.model,
            mock=args.mock,
            target_user_id=args.user_id,
            cleanup_audio=not args.keep_audio,
        )

    elif args.command == "chat":
        interactive_chat(
            base_storage_dir=base_storage,
            target_user_id=args.user_id,
            model_name=args.model,
            backend=args.backend,
            mock=args.mock,
            single_turn_prompt=args.prompt,
            enable_voice=args.voice,
            play_audio=args.play,
            interlocutor_id=args.interlocutor,
        )

    elif args.command == "tts":
        synthesize_user_voice(
            user_id=args.user_id,
            text=args.text,
            base_storage_dir=base_storage,
            output_path=args.output,
            mock=args.mock,
            play=args.play,
        )

    elif args.command == "watch":
        watch_sessions(
            base_storage_dir=base_storage,
            interval=args.interval,
            profile=not args.no_profile,
            delete_audio=not args.keep_audio,
            model_size=args.model_size,
        )

    elif args.command == "user":
        handle_user_command(args, base_storage)

    elif args.command == "context":
        handle_context_command(args, base_storage)


if __name__ == "__main__":
    main()
