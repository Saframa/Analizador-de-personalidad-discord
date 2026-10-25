"""
Corpus Conversacional del Gemelo Digital.
Carga los intercambios reales [Amigo -> Usuario] de las transcripciones, descarta
alucinaciones típicas de Whisper y pares incoherentes, y recupera en cada turno
los ejemplos más parecidos a lo que se está hablando (similitud léxica, 0 tokens).
"""

from __future__ import annotations

import glob
import json
import os
import re
import unicodedata
from typing import Dict, Iterable, List, Optional, Set, Tuple

# Frases que Whisper inventa sobre silencio o ruido (aprendidas de subtítulos de YouTube)
WHISPER_HALLUCINATION_PATTERNS = [
    r"amara\.org",
    r"subt[ií]tulos? (realizados |hechos |creados )?por",
    r"subt[ií]tulos? de la comunidad",
    r"gracias por ver",
    r"gracias por (su|tu) atenci[oó]n",
    r"suscr[ií]bete",
    r"no olvides suscribirte",
    r"dale like",
    r"www\.",
    r"\.com\b",
    r"thank you for watching",
    r"m[uú]sica de fondo",
    r"^\W*(m[uú]sica|aplausos|risas)\W*$",
]
_HALLUCINATION_RE = re.compile("|".join(WHISPER_HALLUCINATION_PATTERNS), re.IGNORECASE)

# Palabras funcionales del español rioplatense que no distinguen a nadie
SPANISH_STOPWORDS: Set[str] = {
    "a", "al", "algo", "algun", "alguna", "alguno", "ante", "aqui", "asi", "aun", "bien", "cada",
    "como", "con", "contra", "cual", "cuando", "de", "del", "desde", "donde", "dos", "e", "el",
    "ella", "ellas", "ello", "ellos", "en", "entre", "era", "eran", "es", "esa", "esas", "ese",
    "eso", "esos", "esta", "estaba", "estan", "estar", "estas", "este", "esto", "estos", "estoy",
    "fue", "fueron", "ha", "habia", "hace", "hacer", "han", "hasta", "hay", "he", "la", "las",
    "le", "les", "lo", "los", "mas", "me", "mi", "mis", "mucho", "muy", "nada", "ni", "no", "nos",
    "nosotros", "o", "otra", "otro", "para", "pero", "poco", "por", "porque", "que", "quien",
    "se", "sea", "ser", "si", "sin", "sobre", "son", "su", "sus", "tambien", "te", "tengo",
    "tiene", "tienen", "toda", "todo", "todos", "tu", "tus", "u", "un", "una", "uno", "unos",
    "va", "vamos", "voy", "vos", "y", "ya", "yo", "ahi", "aca", "ah", "eh", "oh", "bueno",
    "sé", "se", "dice", "digo", "decir", "estan", "estas", "fue", "ir", "ver", "tenes", "tener",
}


def normalize_token(word: str) -> str:
    """Minúsculas y sin tildes, para comparar palabras habladas transcriptas."""
    decomposed = unicodedata.normalize("NFKD", word.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def content_tokens(text: str) -> Set[str]:
    """Tokens con contenido (sin stopwords ni palabras de 1-2 letras)."""
    tokens = {normalize_token(w) for w in re.findall(r"[\wáéíóúñü]+", text, re.IGNORECASE)}
    return {t for t in tokens if len(t) > 2 and t not in SPANISH_STOPWORDS and not t.isdigit()}


def is_whisper_hallucination(text: str) -> bool:
    """Detecta frases fantasma de Whisper y repeticiones en bucle ("no no no no no")."""
    clean = text.strip()
    if not clean:
        return True
    if _HALLUCINATION_RE.search(clean):
        return True
    words = re.findall(r"\w+", clean.lower())
    if len(words) >= 4 and len(set(words)) / len(words) < 0.35:
        return True
    return False


def _word_count(text: str) -> int:
    return len(re.findall(r"\w+", text))


def score_pair(context: str, reply: str) -> float:
    """
    Puntúa qué tan útil es un par [Amigo -> Usuario] como ejemplo de estilo.
    Devuelve 0.0 si debe descartarse.
    """
    if is_whisper_hallucination(context) or is_whisper_hallucination(reply):
        return 0.0
    ctx_words = _word_count(context)
    reply_words = _word_count(reply)
    if ctx_words < 2 or reply_words < 3 or reply_words > 45:
        return 0.0

    score = 1.0
    # Preguntas directas generan las respuestas más reveladoras
    if "?" in context:
        score += 1.0
    # Respuestas de largo conversacional típico
    if 4 <= reply_words <= 20:
        score += 0.5
    # Coherencia: la respuesta retoma algo de lo que le dijeron
    if content_tokens(context) & content_tokens(reply):
        score += 0.75
    # Contexto con algo de contenido (no solo "¡Ay!" o "Pero sí")
    if len(content_tokens(context)) >= 2:
        score += 0.5
    return score


def _session_files(base_storage_dir: str) -> List[str]:
    patterns = [
        os.path.join(base_storage_dir, "raw_sessions", "*", "transcript.json"),
        os.path.join(base_storage_dir, "transcripts", "*", "transcript.json"),
    ]
    files: Set[str] = set()
    for pat in patterns:
        files.update(glob.glob(pat))
    return sorted(files)


_PAIR_CACHE: Dict[Tuple[str, str], Tuple[Tuple[int, float], List[Dict]]] = {}


def load_dialogue_pairs(
    base_storage_dir: str,
    target_user_id: str,
    max_gap_seconds: float = 12.0,
) -> List[Dict]:
    """
    Carga todos los pares [Amigo -> Usuario] válidos del storage, puntuados.
    Cada par: {friend, friend_id, context, reply, session_id, score}.
    Se cachea mientras no cambie la cantidad ni la fecha de las transcripciones.
    """
    files = _session_files(base_storage_dir)
    signature = (len(files), max((os.path.getmtime(f) for f in files), default=0.0))
    cache_key = (os.path.abspath(base_storage_dir), target_user_id)
    cached = _PAIR_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]

    pairs: List[Dict] = []
    seen_replies: Set[str] = set()
    for s_file in files:
        try:
            with open(s_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        session_id = data.get("session_id") or os.path.basename(os.path.dirname(s_file))
        utts = data.get("utterances", [])
        for prev_u, curr_u in zip(utts, utts[1:]):
            if curr_u.get("user_id") != target_user_id or prev_u.get("user_id") == target_user_id:
                continue
            if curr_u.get("start_time", 0.0) - prev_u.get("end_time", 0.0) > max_gap_seconds:
                continue
            context = (prev_u.get("text") or "").strip()
            reply = (curr_u.get("text") or "").strip()
            if reply in seen_replies:
                continue
            score = score_pair(context, reply)
            if score <= 0.0:
                continue
            seen_replies.add(reply)
            pairs.append({
                "friend": prev_u.get("username", "Amigo"),
                "friend_id": prev_u.get("user_id", ""),
                "context": context,
                "reply": reply,
                "session_id": session_id,
                "score": score,
            })

    _PAIR_CACHE[cache_key] = (signature, pairs)
    return pairs


def select_representative_pairs(pairs: List[Dict], k: int) -> List[Dict]:
    """Elige los k mejores pares, repartidos entre sesiones e interlocutores distintos."""
    ranked = sorted(pairs, key=lambda p: p["score"], reverse=True)
    chosen: List[Dict] = []
    used_sessions: Set[str] = set()
    used_friends: Dict[str, int] = {}
    # Primera pasada: diversidad estricta; segunda: completar con los mejores restantes
    for strict in (True, False):
        for p in ranked:
            if len(chosen) >= k:
                return chosen
            if p in chosen:
                continue
            if strict and (p["session_id"] in used_sessions or used_friends.get(p["friend"], 0) >= 2):
                continue
            chosen.append(p)
            used_sessions.add(p["session_id"])
            used_friends[p["friend"]] = used_friends.get(p["friend"], 0) + 1
    return chosen


def retrieve_relevant_pairs(
    pairs: List[Dict],
    query: str,
    k: int = 4,
    exclude: Optional[Iterable[Dict]] = None,
) -> List[Dict]:
    """
    Devuelve los k pares cuyo contexto (o respuesta) más se parece al mensaje actual.
    Similitud por solapamiento de palabras con contenido, desempatando por calidad.
    """
    query_tokens = content_tokens(query)
    if not query_tokens:
        return []
    excluded = {p["reply"] for p in (exclude or [])}
    scored = []
    for p in pairs:
        if p["reply"] in excluded:
            continue
        ctx_overlap = len(query_tokens & content_tokens(p["context"]))
        reply_overlap = len(query_tokens & content_tokens(p["reply"]))
        relevance = ctx_overlap + 0.5 * reply_overlap
        if relevance <= 0:
            continue
        scored.append((relevance + 0.1 * p["score"], p))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in scored[:k]]


def distinctive_vocabulary(vocabulary: Dict[str, int], k: int = 15, min_count: int = 3) -> List[str]:
    """Palabras frecuentes que caracterizan al usuario (sin stopwords ni restos de transcripción)."""
    words = []
    for word, count in sorted(vocabulary.items(), key=lambda x: x[1], reverse=True):
        norm = normalize_token(word)
        if count < min_count or len(norm) < 3 or norm in SPANISH_STOPWORDS or norm.isdigit():
            continue
        words.append(word)
        if len(words) >= k:
            break
    return words


def filter_quotes(quotes: Iterable[str], k: int) -> List[str]:
    """Citas textuales útiles: sin alucinaciones, de 4 a 25 palabras, sin repetir."""
    out: List[str] = []
    seen: Set[str] = set()
    for q in quotes:
        clean = q.strip()
        if clean in seen or is_whisper_hallucination(clean):
            continue
        if not 4 <= _word_count(clean) <= 25:
            continue
        seen.add(clean)
        out.append(clean)
    if len(out) <= k:
        return out
    step = max(1, len(out) // k)
    return out[::step][:k]
