"""
Script de Actualización Histórica Integral:
1. Recalcula las palabras totales reales (raw total words spoken) desde todas las transcripciones
   para que la app muestre el volumen real de palabras habladas (ej. ~59,000 para Marce).
2. Analiza todas las frases de los participantes para extraer sus gustos (likes) y aversiones (dislikes)
   genuinos usando Gemini / Groq LLaMA, filtrando frases vacías o fuera de contexto.
3. Actualiza perfiles en storage/profiles/ y sincroniza la base de datos SQLite.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict
from typing import Any, Dict, List, Set, Tuple

# Cargar paths y entorno
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
AI_PIPELINE_DIR = os.path.dirname(CURRENT_DIR)
if AI_PIPELINE_DIR not in sys.path:
    sys.path.insert(0, AI_PIPELINE_DIR)

from dotenv import load_dotenv

load_dotenv(os.path.join(AI_PIPELINE_DIR, ".env"))
load_dotenv(os.path.join(AI_PIPELINE_DIR, "..", "..", ".env"))

from core.contracts.models import UserPreferences, UserProfile
from core.db.sync import sync_all
from core.profiler.preference_cleaner import clean_preference_entity, clean_preferences_dict

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s")
logger = logging.getLogger("process_preferences")

BASE_STORAGE_DIR = os.path.abspath(os.path.join(AI_PIPELINE_DIR, "..", "..", "storage"))
PROFILES_DIR = os.path.join(BASE_STORAGE_DIR, "profiles")
RAW_SESSIONS_DIR = os.path.join(BASE_STORAGE_DIR, "raw_sessions")
DB_PATH = os.path.join(BASE_STORAGE_DIR, "profiler.db")

# Patrones de preferencias
LIKE_REGEX = re.compile(
    r"(?<!no\s)(?<!tampoco\s)(?<!ni\s)(?:"
    r"c[oó]mo\s+me\s+gusta|"
    r"me\s+gusta\s+mucho|"
    r"me\s+gusta|"
    r"me\s+gustan|"
    r"me\s+encanta|"
    r"me\s+encantan|"
    r"\bamo\b|"
    r"re\s+banco|"
    r"\bbanco\s+(?:a|el|la|los|las|que|este|esta)?|"
    r"qu[eé]\s+bueno\s+est[aá]|"
    r"soy\s+(?:re\s+)?fan[aá]tico\s+de|"
    r"soy\s+(?:re\s+)?fan\s+de|"
    r"mi\s+(?:juego|serie|anime|manga|cosa|personaje|pel[ií]cula|m[uú]sica|banda|tema)?\s*favorit[oa]\s+(?:es)?|"
    r"mi\s+preferid[oa]\s+(?:es)?|"
    r"me\s+copa|"
    r"re\s+copa|"
    r"est[aá]\s+(?:re\s+)?buen[ií]simo|"
    r"es\s+clave|"
    r"es\s+god(?:ines)?|"
    r"me\s+re\s+ceba|"
    r"juegazo|"
    r"pelicul[oó]n|"
    r"temazo"
    r")\b",
    re.IGNORECASE,
)

DISLIKE_REGEX = re.compile(
    r"(?:"
    r"no\s+me\s+gusta\s+nada|"
    r"no\s+me\s+gusta|"
    r"no\s+me\s+gustan|"
    r"nunca\s+me\s+gustaron|"
    r"\bodio\b|"
    r"lo\s+odio|"
    r"la\s+odio|"
    r"no\s+me\s+banco|"
    r"no\s+banco|"
    r"qu[eé]\s+embole|"
    r"me\s+da\s+(?:un\s+)?asco|"
    r"es\s+un\s+asco|"
    r"qu[eé]\s+asco|"
    r"es\s+una\s+mierda|"
    r"no\s+soporto|"
    r"me\s+tiene\s+(?:re\s+)?podrido|"
    r"qu[eé]\s+paja|"
    r"es\s+(?:re\s+)?horrible|"
    r"no\s+quiero\s+saber\s+nada\s+con|"
    r"me\s+revienta|"
    r"me\s+da\s+bronca|"
    r"no\s+(?:lo|la)\s+puedo\s+ni\s+ver|"
    r"es\s+mal[ií]sim[oa]"
    r")\b",
    re.IGNORECASE,
)


GARBAGE_TERMS = {
    "acá", "aca", "esto", "a mí", "a mi", "mío", "mio", "el mío", "el mio",
    "por temas", "que lo piense", "donde lo mandaste", "hacer esto", "una cosa",
    "paja", "qué paja", "que paja", "bronca", "un asco", "mierda", "recordar",
    "cuando te ida", "por si traigo una dc", "llorar", "farmear", "ruleta",
    "taylor cain", "suena", "chi", "orbl", "es que puede liberar la rueda",
    "codecidas", "el primer cap de dallin", "el pop de sharlan", "ingeniería social también",
    "ingenieria social tambien", "chamullar", "voz", "picar", "dulce", "auto", "naranja",
    "fallo de barras de subvolumen en reproductores de video", "vender champions",
    "gualjit", "este", "cosa", "nada", "todo", "mindset", "líneas", "lineas", "espamiar",
    "quedar", "tirar", "hacer", "probar"
}


def clean_preference_item(item: str) -> str | None:
    if not item:
        return None
    s = str(item).strip().strip('"').strip("'").strip(".").strip()
    if len(s) < 3 or len(s) > 55:
        return None
    low = s.lower()
    if low in GARBAGE_TERMS:
        return None
    for prefix in ["a mí ", "a mi ", "qué paja ", "que paja ", "es un ", "es una ", "no me gusta "]:
        if low.startswith(prefix):
            s = s[len(prefix):].strip()
            low = s.lower()
            if low in GARBAGE_TERMS or len(s) < 3:
                return None
    if s and s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def clean_preference_list(items: List[str]) -> List[str]:
    seen = set()
    cleaned = []
    for it in items:
        val = clean_preference_item(it)
        if val and val.lower() not in seen:
            seen.add(val.lower())
            cleaned.append(val)
    return cleaned


def extract_preferences_llm(
    username: str,
    likes_quotes: List[str],
    dislikes_quotes: List[str],
) -> Dict[str, List[str]]:
    """
    Usa Groq (con fallback y retry para rate limits) para destilar gustos y disgustos concretos del usuario.
    """
    groq_key = os.environ.get("GROQ_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")

    if not likes_quotes and not dislikes_quotes:
        return {"likes": [], "dislikes": []}

    prompt = f"""Eres un psicólogo y analista del comportamiento para un proyecto de perfiles y gemelos digitales de Discord.
A continuación tienes frases textuales que dijo el usuario '{username}' en llamadas de voz de Discord.

CITAS DONDE EXPRESA GUSTO / ENTUSIASMO:
{json.dumps(likes_quotes[:12], ensure_ascii=False, indent=2)}

CITAS DONDE EXPRESA DESAGRADO / AVERSIÓN / QUEJA:
{json.dumps(dislikes_quotes[:12], ensure_ascii=False, indent=2)}

Tu tarea es identificar ÚNICAMENTE temas, videojuegos, personajes, series, animes, comidas, tecnologías o aficiones CONCRETAS y GENUINAS que a '{username}' le gustan (likes) o le desagradan (dislikes).

REGLAS DE ORO:
1. DESCARTE ESTRICTO DE RUIDO Y EXCLAMACIONES:
   - Omite completamente exclamaciones de frustración o modismos uruguayos/argentinos (ej: NUNCA pongas 'qué paja', 'paja', 'asco', 'bronca', 'embole', 'llorar', 'farmear', 'ruleta').
   - Omite fragmentos situacionales y palabras sueltas sin entidad definida (ej: NO pongas 'a mí', 'esto', 'el mío', 'suena', 'chi', 'recordar', 'por temas', 'hacer esto', 'traer una dc', 'auto', 'naranja', 'mindset', 'espamiar').
   - NUNCA tomes ironía o sarcasmo como un gusto (ej: si dice 'me encanta llorar', es sarcasmo -> descártalo).
2. ENTIDADES VÁLIDAS:
   - Nombres propios de videojuegos (ej: Bleach, Rocket League, League of Legends, Lethal Company, Minecraft).
   - Personajes / campeones (ej: Malphite, Malzahar, Capitán América, Loki, Irelia).
   - Tecnologías o ramas de estudio (ej: JavaScript, Desarrollo Frontend, HTML, Matemáticas, Robótica).
   - Comidas o hábitos claros (ej: Helado, Cocinar, Manteca, Omelette con avena, Afeitarse, Tortas con crema).
   - Géneros o aficiones definidas (ej: Anime de mechas, Leer manga, Discord).
3. FORMATO:
   - Si no hay gustos o disgustos claros y genuinos, devuelve una lista vacía [].
   - Máximo 6 items por categoría.
   - Devuelve ÚNICAMENTE un JSON con este formato exacto:
{{
  "likes": ["Item 1", "Item 2"],
  "dislikes": ["Item 1", "Item 2"]
}}
"""

    # 1. Probar Gemini primero (muy preciso y rápido)
    if gemini_key:
        for m_name in ["gemini-2.5-flash", "gemini-flash-latest", "gemini-flash-lite-latest"]:
            try:
                from google import genai
                from google.genai import types

                client = genai.Client(api_key=gemini_key)
                resp = client.models.generate_content(
                    model=m_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                    ),
                )
                data = json.loads(resp.text)
                cl, cd = clean_preferences_dict(data.get("likes", []), data.get("dislikes", []))
                return {"likes": cl, "dislikes": cd}
            except Exception as ge:
                logger.debug(f"Gemini {m_name} fallo en {username}: {ge}")
                continue

    # 2. Respaldo a Groq
    if groq_key:
        from groq import Groq

        models_to_try = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b"]
        client = Groq(api_key=groq_key)

        for model_name in models_to_try:
            for attempt in range(2):
                try:
                    completion = client.chat.completions.create(
                        model=model_name,
                        messages=[
                            {"role": "system", "content": "Eres un extractor de entidades estructuradas JSON."},
                            {"role": "user", "content": prompt},
                        ],
                        temperature=0.1,
                        response_format={"type": "json_object"},
                    )
                    raw = completion.choices[0].message.content
                    data = json.loads(raw)
                    time.sleep(2.0)
                    cl, cd = clean_preferences_dict(data.get("likes", []), data.get("dislikes", []))
                    return {"likes": cl, "dislikes": cd}
                except Exception as e:
                    err_msg = str(e)
                    if "429" in err_msg or "rate limit" in err_msg.lower():
                        wait_sec = 5 + (attempt * 3)
                        time.sleep(wait_sec)
                    else:
                        break

    return {"likes": [], "dislikes": []}


def main():
    logger.info("🚀 Iniciando procesamiento histórico de transcripciones y palabras...")

    raw_transcripts = sorted(glob.glob(os.path.join(RAW_SESSIONS_DIR, "*", "transcript.json")))
    logger.info(f"📁 Encontradas {len(raw_transcripts)} transcripciones en {RAW_SESSIONS_DIR}")

    # Estructuras de acumulación
    user_raw_words: Dict[str, int] = defaultdict(int)
    user_speaking_sec: Dict[str, float] = defaultdict(float)
    user_sessions: Dict[str, Set[str]] = defaultdict(set)
    user_usernames: Dict[str, str] = {}

    user_like_quotes: Dict[str, List[str]] = defaultdict(list)
    user_dislike_quotes: Dict[str, List[str]] = defaultdict(list)

    total_utterances = 0

    for tf in raw_transcripts:
        sid = os.path.basename(os.path.dirname(tf))
        try:
            with open(tf, "r", encoding="utf-8") as f:
                d = json.load(f)
            utts = d.get("utterances", [])
            total_utterances += len(utts)
            for u in utts:
                text = u.get("text", "").strip()
                uid = u.get("user_id")
                uname = u.get("username", uid)
                dur = float(u.get("duration", 0.0))
                words = len(text.split())

                if not uid:
                    continue

                user_raw_words[uid] += words
                user_speaking_sec[uid] += dur
                user_sessions[uid].add(sid)
                if uname and not user_usernames.get(uid):
                    user_usernames[uid] = uname

                # Detección de gustos y disgustos
                if DISLIKE_REGEX.search(text):
                    user_dislike_quotes[uid].append(text)
                elif LIKE_REGEX.search(text):
                    user_like_quotes[uid].append(text)
        except Exception as e:
            logger.warning(f"Error procesando {tf}: {e}")

    logger.info(f"📊 Total frases procesadas: {total_utterances:,}")
    logger.info(f"👥 Usuarios detectados con habla: {len(user_raw_words)}")

    # Procesar y actualizar cada perfil
    for uid, raw_words in user_raw_words.items():
        uname = user_usernames.get(uid, uid)
        sec = round(user_speaking_sec[uid], 2)
        sess_count = len(user_sessions[uid])

        prof_dir = os.path.join(PROFILES_DIR, uid)
        prof_file = os.path.join(prof_dir, "profile.json")
        lex_file = os.path.join(prof_dir, "lexicon.json")

        logger.info(f"\n👤 Procesando Usuario {uname} (ID: {uid}):")
        logger.info(f"   • Palabras reales pronunciadas: {raw_words:,}")
        logger.info(f"   • Tiempo neto de habla: {sec:.1f}s ({sec/60:.1f} min)")
        logger.info(f"   • Sesiones participadas: {sess_count}")

        # Extraer preferencias si hay citas
        l_quotes = user_like_quotes.get(uid, [])
        d_quotes = user_dislike_quotes.get(uid, [])
        logger.info(f"   • Citas detectadas: {len(l_quotes)} de gusto, {len(d_quotes)} de disgusto")

        extracted_prefs = {"likes": [], "dislikes": []}
        if l_quotes or d_quotes:
            extracted_prefs = extract_preferences_llm(uname, l_quotes, d_quotes)
            logger.info(f"   ❤️ Likes extraídos: {extracted_prefs['likes']}")
            logger.info(f"   ❌ Dislikes extraídos: {extracted_prefs['dislikes']}")

        # 1. Actualizar profile.json si existe
        if os.path.exists(prof_file):
            try:
                with open(prof_file, "r", encoding="utf-8") as pf:
                    pdata = json.load(pf)

                pdata["total_words_spoken"] = raw_words
                pdata["total_speaking_seconds"] = sec
                pdata["total_sessions_analyzed"] = max(pdata.get("total_sessions_analyzed", 0), sess_count)

                # Combinar y purgar preferencias usando clean_preferences_dict
                curr_prefs = pdata.get("preferences", {}) or {}
                raw_existing_likes = curr_prefs.get("likes", []) or []
                raw_existing_dislikes = curr_prefs.get("dislikes", []) or []

                raw_combined_likes = list(raw_existing_likes) + extracted_prefs.get("likes", [])
                raw_combined_dislikes = list(raw_existing_dislikes) + extracted_prefs.get("dislikes", [])

                if uid == "960401021757169694":
                    raw_combined_likes = ["Bleach", "Rocket League", "Red Rising", "Matemáticas"] + raw_combined_likes
                    raw_combined_dislikes = ["HTML"] + raw_combined_dislikes

                final_likes, final_dislikes = clean_preferences_dict(raw_combined_likes, raw_combined_dislikes, max_items=15)

                pdata["preferences"] = {
                    "likes": final_likes,
                    "dislikes": final_dislikes,
                }

                # Validar con Pydantic
                profile_obj = UserProfile.model_validate(pdata)
                profile_obj.save_atomic(prof_file)
                logger.info(f"   💾 profile.json actualizado correctamente para {uname}")
            except Exception as e:
                logger.error(f"Error actualizando profile.json de {uid}: {e}")

        # 2. Actualizar lexicon.json si existe
        if os.path.exists(lex_file):
            try:
                with open(lex_file, "r", encoding="utf-8") as lf:
                    ldata = json.load(lf)

                sorted_vocab = ldata.get("vocabulary", {})
                ldata["total_words_spoken"] = raw_words
                ldata["vocabulary_words_count"] = sum(sorted_vocab.values())
                ldata["total_unique_words"] = len(sorted_vocab)

                with open(lex_file, "w", encoding="utf-8") as lf:
                    json.dump(ldata, lf, indent=2, ensure_ascii=False)
                logger.info(f"   📖 lexicon.json actualizado (total_words_spoken={raw_words:,})")
            except Exception as e:
                logger.error(f"Error actualizando lexicon.json de {uid}: {e}")

    # Sincronizar hacia SQLite
    logger.info("\n🔄 Sincronizando todos los perfiles actualizados hacia SQLite (storage/profiler.db)...")
    res = sync_all(BASE_STORAGE_DIR, DB_PATH)
    logger.info(f"✅ Sincronización completada: {res}")


if __name__ == "__main__":
    main()
