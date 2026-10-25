"""
Módulo de Normalización, Limpieza y Validación de Preferencias (Likes & Dislikes).
Garantiza que únicamente entidades legítimas (juegos, animes, comidas, aficiones, pasiones)
sean registradas, descartando fragmentos de oraciones, sarcasmo y ruido de llamadas.
"""

from __future__ import annotations

import re
from typing import List, Optional, Set, Tuple

# Términos que bajo ninguna circunstancia constituyen una afición, gusto o disgusto
INVALID_EXACT_TERMS: Set[str] = {
    # Adverbios temporales y espaciales
    "todavía", "todavia", "acá", "aca", "ahora", "después", "despues", "siempre", "nunca", "ya", "ahí", "ahi",
    # Pronombres, demostrativos y deícticos
    "este", "esta", "esto", "estos", "estas", "ese", "esa", "eso", "esos", "esas", "aquel", "aquella",
    "a mí", "a mi", "el mío", "el mio", "nada", "todo", "algo", "uno", "una", "unos", "unas", "cosa", "cosas",
    # Exclamaciones de frustración / modismos no relacionados a aficiones
    "paja", "qué paja", "que paja", "asco", "qué asco", "que asco", "bronca", "embole", "mierda", "ruleta",
    "gay", "trolo", "porra", "mindset", "dar flama", "tirar hate", "chamullar",
    # Parentescos o personas genéricas
    "hermano", "amigo", "mamá", "mama", "papá", "papa", "tío", "tio", "primo",
    # Conceptos abstractos o alucinaciones técnicas
    "tecnología", "tecnologia", "ingeniería", "ingenieria", "código", "codigo",
    # Fragmentos situacionales y observaciones de software/discord
    "ocho horas de trabajo", "las ocho horas de trabajo", "pensar en la pregunta",
    "el ícone cambia a negro", "el icono cambia a negro", "ícone cambia a negro", "icono cambia a negro",
    "la imagen", "efectos del discord", "con el control 3", "porque con el control 3",
    "y me", "va de bleach", "traer una dc", "tirar cosas de la ulti", "la nomenclatura",
    "1 sobre raíz de 2", "1 sobre raiz de 2", "este método", "este metodo", "la respuesta",
    "el ejercicio", "suena", "chi", "orbl", "vender champions", "gualjit", "espamiar",
    "lineas", "líneas", "textos muy largos con exceso de info", "jugar sin mending",
    "por temas", "la 5.3.0", "tortura"
}

# Prefijos que denotan oraciones subordinadas rotas (deben descartarse por completo)
DISCARD_PREFIXES: Tuple[str, ...] = (
    "porque ",
    "por que ",
    "y me ",
    "pero ",
    "cuando ",
    "si ",
    "donde ",
    "es que ",
    "que ",
    "como ",
    "al ",
    "del ",
    "para ",
    "por ",
)

# Patrones de verbos conjugados situacionales que delatan oraciones en vez de entidades
SITUATIONAL_VERB_REGEX = re.compile(
    r"\b(?:cambia|cambió|hace|hizo|hagan|tienen|tenemos|puedo|puede|pueden|estaba|estabas|"
    r"estamos|fuimos|dijimos|vimos|veo|salía|salia|quede|queda|quedan|dio|dan|iba|iban|"
    r"haciendo|diciendo|pensar|tirar|vender|abrir|cerrar)\b",
    re.IGNORECASE
)

# Unificación canónica de términos frecuentes
CANONICAL_SYNONYMS = {
    "afeitarme": "Afeitarse",
    "afeitarse": "Afeitarse",
    "rojo": "Color rojo",
    "azul": "Color azul",
    "blanco": "Color blanco",
    "negro": "Color negro",
    "league of legends": "League of Legends",
    "lol": "League of Legends",
    "rocket league": "Rocket League",
    "lethal company": "Lethal Company",
    "kingdom come": "Kingdom Come",
    "balatro": "Balatro",
    "minecraft": "Minecraft",
    "bleach": "Bleach",
    "red rising": "Red Rising",
    "reggaeton viejo": "Reggaetón clásico",
    "anime de mechas": "Anime de mechas",
    "leer manga": "Leer manga",
    "manga": "Leer manga",
    "omelette con avena": "Omelette con avena",
    "manteca": "Manteca",
    "mouse pesados": "Mouse pesados",
    "malzahar": "Malzahar (campeón LoL)",
    "fizz": "Fizz (campeón LoL)",
    "malphite": "Malphite (campeón LoL)",
    "irelia": "Irelia (campeón LoL)",
    "irelia con corazón de acero": "Irelia con Corazón de Acero",
    "capitán américa": "Capitán América",
    "loki": "Loki",
    "cocinar": "Cocinar",
    "helado": "Helado",
    "puré": "Puré",
    "pure": "Puré",
    "matemáticas": "Matemáticas",
    "matematicas": "Matemáticas",
    "robótica": "Robótica",
    "robotica": "Robótica",
    "torta con crema": "Torta con crema",
    "tortas con crema": "Torta con crema",
}


def clean_preference_entity(item: str) -> Optional[str]:
    """
    Evalúa y limpia una entidad de preferencia.
    Retorna el nombre formateado y capitalizado, o None si es inválida o ruido.
    """
    if not item or not isinstance(item, str):
        return None

    raw = item.strip().strip('"').strip("'").strip(".").strip(",")
    low = raw.lower()

    # Longitud mínima y máxima razonable para un nombre de entidad/afición
    if len(low) < 3 or len(low) > 35:
        return None

    # Descarte de términos exactos en blacklist
    if low in INVALID_EXACT_TERMS:
        return None

    # Descarte de frases subordinadas rotas (ej: "porque con el control 3", "y me fui")
    for pref in DISCARD_PREFIXES:
        if low.startswith(pref):
            return None

    # Descarte si contiene verbos situacionales en frases largas (más de 2 palabras)
    words = low.split()
    if len(words) >= 3 and SITUATIONAL_VERB_REGEX.search(low):
        return None

    # Quitar artículos iniciales ("el", "la", "los", "las", "un", "una", "de", "a")
    clean = re.sub(
        r"^(?:el|la|los|las|un|una|unos|unas|de|a|mi|mis)\s+",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()

    # Descarte si es puramente numérico o no contiene letras
    if clean.isdigit() or not re.search(r"[a-zA-ZáéíóúñüÁÉÍÓÚÑÜ]", clean):
        return None

    low_clean = clean.lower()
    if len(low_clean) < 3 or low_clean in INVALID_EXACT_TERMS:
        return None

    # Chequear si existe forma canónica unificada
    if low_clean in CANONICAL_SYNONYMS:
        return CANONICAL_SYNONYMS[low_clean]

    # Capitalización natural
    if len(clean) >= 2:
        return clean[0].upper() + clean[1:]
    return clean.capitalize()


def clean_preferences_dict(
    likes: List[str],
    dislikes: List[str],
    max_items: int = 15,
) -> Tuple[List[str], List[str]]:
    """
    Limpia, valida, deduplica y concilia listas de likes y dislikes.
    Garantiza que una misma entidad no esté en ambas listas a la vez.
    """
    valid_likes: List[str] = []
    seen_likes_lower: Set[str] = set()

    for item in likes or []:
        cleaned = clean_preference_entity(item)
        if cleaned and cleaned.lower() not in seen_likes_lower:
            seen_likes_lower.add(cleaned.lower())
            valid_likes.append(cleaned)

    valid_dislikes: List[str] = []
    seen_dislikes_lower: Set[str] = set()

    for item in dislikes or []:
        cleaned = clean_preference_entity(item)
        if cleaned and cleaned.lower() not in seen_dislikes_lower:
            seen_dislikes_lower.add(cleaned.lower())
            valid_dislikes.append(cleaned)

    # Resolución de contradicciones: si está en dislikes, remover de likes
    final_likes = [l for l in valid_likes if l.lower() not in seen_dislikes_lower]
    final_dislikes = valid_dislikes

    return final_likes[:max_items], final_dislikes[:max_items]
