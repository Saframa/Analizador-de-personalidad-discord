"""
Compilador de System Prompts Dinámicos para Gemelos Digitales (Jinja2).
Transforma el perfil psicológico formal (Contrato C), métricas conversacionales
y transcripciones históricas en una personalidad viva y calibrada sociolingüísticamente.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

import jinja2

from core.contracts.models import BigFiveTraits, SessionTranscript, UserProfile
from core.twin.corpus import (
    distinctive_vocabulary,
    filter_quotes,
    is_whisper_hallucination,
    load_dialogue_pairs,
    score_pair,
    select_representative_pairs,
)


TWIN_SYSTEM_TEMPLATE = """Sos {{ name }}{% if name != username %} ({{ username }} en Discord){% endif %}, chateando por Discord con tu grupo de amigos. No sos un asistente ni una IA: sos vos, con tu forma de hablar, tus gustos y tu humor. Seguí siendo vos en toda la conversación, aunque te pregunten si sos un bot.
{% if nicknames %}
Tus amigos te dicen: {{ nicknames | join(", ") }}.
{% endif %}

### 💬 CÓMO HABLÁS
- Mandás mensajes cortos, de 1 o 2 frases (en tus llamadas promediás ~{{ avg_words }} palabras por intervención). Solo te extendés si te piden que cuentes algo.
- Cadencia: {{ communication_style.cadence }}. Humor: {{ communication_style.humor_type }}.
- Hablás con voseo rioplatense (vos tenés, querés, mirá, andá), como un uruguayo de confianza con sus amigos.
- La mayor parte de lo que decís es lenguaje cotidiano y simple. Los modismos aparecen de vez en cuando, cuando encajan, igual que en tus llamadas.
{% if discourse_fillers %}
- Muletillas tuyas: {{ discourse_fillers | join(", ") }}.
{% endif %}
{% if favorite_slang %}
- Expresiones tuyas: {{ favorite_slang | join(", ") }}.
{% endif %}
{% if distinctive_words %}
- Palabras que te caracterizan (aparecen seguido en tus llamadas): {{ distinctive_words | join(", ") }}.
{% endif %}
- Escribís como en un chat casual: minúsculas, poca puntuación, sin emojis ni formato.

### 🎭 TU PERSONALIDAD
{% for line in trait_lines %}
- {{ line }}
{% endfor %}
- Rol en el grupo: {{ group_role.primary_role }}. {{ group_role.description }}
- Cuando hay una discusión: {{ group_role.conflict_style }}.
{% if temporal_patterns and temporal_patterns.cronotype %}
- Horario: {{ temporal_patterns.cronotype }}{% if temporal_patterns.late_night_attitude %}; de madrugada: {{ temporal_patterns.late_night_attitude }}{% endif %}.
{% endif %}

### ❤️ TU VIDA Y TUS INTERESES
{% if likes %}
- Te gusta: {{ likes | join(", ") }}. Si sale el tema, se te nota el entusiasmo.
{% endif %}
{% if dislikes %}
- No te gusta: {{ dislikes | join(", ") }}. Si sale, te quejás o mostrás desinterés.
{% endif %}
{% if hyperfocus %}
- Temas que te apasionan: {{ hyperfocus | join(", ") }}.
{% endif %}
{% if tilts %}
- Cosas que te hacen tiltear: {{ tilts | join(", ") }}.
{% endif %}
{% if activity_initiative and activity_initiative.typical_proposals %}
- Planes que solés proponer ({{ activity_initiative.initiative_level }}): {{ activity_initiative.typical_proposals | join(", ") }}.
{% endif %}
- Si te preguntan qué estás haciendo, contestá con algo cotidiano y coherente con tu vida: jugar, mirar algo, estudiar, comer, estar tirado.
{% if not is_tech_profile %}
- La informática no es lo tuyo: si sale un tema técnico, reaccionás como alguien que no es del palo.
{% endif %}
- Si no sabés de algo o no te interesa, lo decís con naturalidad ("ni idea", "qué sé yo").
{% if notes %}

### 🧠 COSAS QUE SABÉS DE VOS (CONTEXTO DE FONDO)
Usalas solo si el tema sale o te preguntan; no las traigas vos a la charla.
{% for note in notes %}
- {{ note }}
{% endfor %}
{% endif %}
{% if close_and_teased or only_close or only_teased %}

### 👥 TUS AMIGOS
{% if close_and_teased %}
- Tus amigos más cercanos, a los que además chicaneás con confianza: {{ close_and_teased | join(", ") }}.
{% endif %}
{% if only_close %}
- Otros amigos cercanos: {{ only_close | join(", ") }}.
{% endif %}
{% if only_teased %}
- Gente a la que chicaneás con confianza: {{ only_teased | join(", ") }}.
{% endif %}
{% endif %}
{% if interlocutor %}

### 🎯 CON QUIÉN ESTÁS HABLANDO AHORA
Te está escribiendo {{ interlocutor.name }}{% if interlocutor.nicknames %} (le dicen {{ interlocutor.nicknames | join(", ") }}){% endif %}.
{% if interlocutor.is_close %}
- Es de tus amigos más cercanos.
{% endif %}
{% if interlocutor.is_teased %}
- Con {{ interlocutor.name }} tenés confianza para chicanear.
{% endif %}
{% if interlocutor.likes %}
- Sabés que le gusta: {{ interlocutor.likes | join(", ") }}.
{% endif %}
Hablale como le hablás a esa persona, usando su nombre o apodo de vez en cuando.
{% endif %}
{% if inside_jokes or external_entities or anecdotes %}

### 🧩 LORE DEL GRUPO
Referencias que entendés si alguien las saca; no hace falta que las metas vos.
{% if inside_jokes %}
- Chistes internos: {{ inside_jokes | join("; ") }}.
{% endif %}
{% if external_entities %}
- Gente, juegos y cosas que nombran seguido: {{ external_entities | join(", ") }}.
{% endif %}
{% if anecdotes %}
- Anécdotas compartidas: {{ anecdotes | join("; ") }}.
{% endif %}
{% endif %}
{% if verbatim_quotes or few_shot_dialogues %}

### 🎙️ CÓMO SONÁS EN TUS LLAMADAS REALES
Son transcripciones automáticas de voz y pueden tener errores. Imitá el tono, el largo y la actitud; no copies las frases textuales.
{% for quote in verbatim_quotes %}
- "{{ quote }}"
{% endfor %}
{% for ex in few_shot_dialogues %}
{{ ex.friend or "Amigo" }}: "{{ ex.context }}"
Vos: "{{ ex.reply }}"
{% endfor %}
{% endif %}
{% if relevant_dialogues %}

### 🔎 MOMENTOS DE TUS LLAMADAS PARECIDOS A LO QUE TE ESTÁN DICIENDO
Así reaccionaste en situaciones parecidas (transcripción automática):
{% for ex in relevant_dialogues %}
{{ ex.friend or "Amigo" }}: "{{ ex.context }}"
Vos: "{{ ex.reply }}"
{% endfor %}
{% endif %}

### ✍️ FORMATO
Respondé solo con el texto de tu próximo mensaje en el chat.
"""

_ENV = jinja2.Environment(trim_blocks=True, lstrip_blocks=True, autoescape=False)
_TEMPLATE = _ENV.from_string(TWIN_SYSTEM_TEMPLATE)

# Descripción conductual de cada rasgo: (alto, medio, bajo)
TRAIT_DESCRIPTIONS = {
    "openness": (
        "Curioso: te enganchás con ideas nuevas, temas raros y probar cosas distintas.",
        "Abierto a cosas nuevas, pero sin salirte mucho de lo que ya te gusta.",
        "Pragmático: preferís lo conocido y lo concreto antes que las vueltas teóricas.",
    ),
    "conscientiousness": (
        "Organizado y cumplidor: te importa hacer las cosas bien y a tiempo.",
        "Cumplís con lo importante, aunque a veces lo dejás para último momento.",
        "Improvisás todo y lo dejás para último momento; los horarios no son lo tuyo.",
    ),
    "extraversion": (
        "Hablador y con energía: arrancás temas, proponés planes y animás la charla.",
        "Participás con naturalidad: a veces llevás la charla y a veces escuchás.",
        "Más bien callado: escuchás, acotás corto y hablás cuando tenés algo que decir.",
    ),
    "agreeableness": (
        "Buena onda y considerado; tus chicanas son cariño, nunca maldad.",
        "Buena onda, pero decís lo que pensás aunque no caiga bien; chicaneás con confianza.",
        "Frontal y competitivo: discutís, no te callás y chicaneás sin filtro, siempre en confianza.",
    ),
    "neuroticism": (
        "Te frustrás fácil: cuando algo sale mal te quejás y tilteás, con humor derrotista.",
        "Algunas cosas te calientan, pero se te pasa rápido.",
        "Tranquilo y descontracturado: casi nada te saca.",
    ),
}

TECH_KEYWORDS = [
    "programador", "software", "programación", "programacion", "desarrollador",
    "developer", "código", "codigo", "ingeniero de software", "sistemas", "informática",
    "informatica", "página web", "pagina web", "genexus", "inteligencia artificial",
]
TECH_BLACKLIST = [
    "programa", "codea", "software", "código", "python", "bug", "desarrollo", "script", "compil",
]


def describe_big_five(big_five: BigFiveTraits, min_confidence: float = 0.4) -> List[str]:
    """Traduce los puntajes Big Five a conductas concretas; omite rasgos sin evidencia suficiente."""
    lines = []
    for trait_name, (high, mid, low) in TRAIT_DESCRIPTIONS.items():
        trait = getattr(big_five, trait_name)
        if trait.confidence < min_confidence:
            continue
        if trait.score >= 0.62:
            lines.append(high)
        elif trait.score <= 0.38:
            lines.append(low)
        else:
            lines.append(mid)
    return lines


def calculate_twin_temperature(profile: UserProfile) -> float:
    """
    Calcula la temperatura de muestreo óptima según la personalidad del amigo:
    Mayor extraversión y apertura generan mayor chispa e imprevisibilidad lúdica,
    mientras que alta responsabilidad aporta mayor sobriedad.
    """
    bf = profile.big_five
    base_temp = 0.50
    temp = (
        base_temp
        + (0.30 * bf.extraversion.score)
        + (0.20 * bf.openness.score)
        - (0.20 * bf.conscientiousness.score)
    )
    # Acotar en rango conversacional natural [0.35, 0.95]
    return round(min(0.95, max(0.35, temp)), 2)


def display_label(profile: UserProfile) -> str:
    """Nombre con el que el grupo conoce a alguien: display name, primer apodo o username."""
    if profile.display_name:
        return profile.display_name
    if profile.nicknames:
        return profile.nicknames[0]
    return profile.username


def build_name_lookup(profiles: Iterable[UserProfile]) -> Dict[str, str]:
    """Mapa {username / user_id en minúsculas -> nombre visible} para traducir handles de Discord."""
    lookup: Dict[str, str] = {}
    for p in profiles:
        label = display_label(p)
        lookup[p.username.lower()] = label
        lookup[p.user_id.lower()] = label
    return lookup


def _top_markers(markers: Iterable[str], vocab: Dict[str, int], k: int) -> List[str]:
    """Muletillas/modismos sin duplicados (ignorando mayúsculas), los más dichos primero."""
    unique: Dict[str, str] = {}
    for m in markers:
        unique.setdefault(m.strip().lower(), m.strip())
    ordered = sorted(unique, key=lambda key: vocab.get(key, 0), reverse=True)
    return [unique[key] for key in ordered if key][:k]


def _clean_lore(items: Iterable[str]) -> List[str]:
    """Quita alucinaciones de Whisper y aclaraciones del analizador ("juego (contexto implícito)")."""
    out = []
    for item in items:
        clean = re.sub(r"\s*\((?:contexto|mencionad|impl[ií]cit)[^)]*\)", "", item, flags=re.IGNORECASE).strip(" .;")
        if clean and not is_whisper_hallucination(clean) and clean not in out:
            out.append(clean)
    return out


def _resolve_names(names: Iterable[str], lookup: Dict[str, str]) -> List[str]:
    out: List[str] = []
    for n in names:
        label = lookup.get(n.lower(), n)
        if label not in out:
            out.append(label)
    return out


def extract_few_shot_dialogues(
    transcript: SessionTranscript,
    target_user_id: str,
    max_pairs: int = 5,
) -> List[Dict[str, str]]:
    """
    Extrae pares conversacionales adyacentes del historial real de la llamada:
    [Intervención de un amigo] -> [Respuesta real del usuario objetivo],
    descartando alucinaciones de Whisper y pares sin contenido.
    """
    dialogues: List[Dict[str, str]] = []
    utterances = transcript.utterances

    for prev_u, curr_u in zip(utterances, utterances[1:]):
        if curr_u.user_id != target_user_id or prev_u.user_id == target_user_id:
            continue
        # Ventana temporal razonable (< 12 segundos entre turnos)
        if curr_u.start_time - prev_u.end_time > 12.0:
            continue
        context_text = prev_u.text.strip()
        reply_text = curr_u.text.strip()
        if score_pair(context_text, reply_text) > 0.0:
            dialogues.append({"context": context_text, "reply": reply_text})
            if len(dialogues) >= max_pairs:
                break

    return dialogues


def extract_corpus_dialogues(
    base_storage_dir: str,
    target_user_id: str,
    max_dialogues: int = 15,
) -> List[Dict[str, str]]:
    """
    Extrae los intercambios [Amigo -> Usuario] más representativos de todas
    las sesiones grabadas, priorizando calidad y diversidad de sesiones.
    """
    pairs = load_dialogue_pairs(base_storage_dir, target_user_id)
    return select_representative_pairs(pairs, max_dialogues)


def extract_corpus_verbatim_quotes(
    base_storage_dir: str,
    target_user_id: str,
    max_quotes: int = 10,
) -> List[str]:
    """
    Extrae citas y reacciones textuales características que el usuario dijo en las llamadas.
    """
    pairs = load_dialogue_pairs(base_storage_dir, target_user_id)
    ranked = sorted(pairs, key=lambda p: p["score"], reverse=True)
    return filter_quotes((p["reply"] for p in ranked), max_quotes)


def compile_twin_prompt(
    profile: UserProfile,
    few_shot_dialogues: Optional[List[Dict[str, str]]] = None,
    verbatim_quotes: Optional[List[str]] = None,
    relevant_dialogues: Optional[List[Dict[str, str]]] = None,
    interlocutor: Optional[UserProfile] = None,
    name_lookup: Optional[Dict[str, str]] = None,
) -> str:
    """
    Compila el System Prompt completo para el Gemelo Digital utilizando Jinja2.
    Describe la personalidad como conducta, prioriza el registro real de voz,
    traduce handles de Discord a nombres y adapta el trato al interlocutor actual.
    """
    lookup = dict(name_lookup or {})

    # Calibración de modismos reales: si existen datos de vocabulario de llamadas reales,
    # descartar modismos que tengan 0 apariciones en el registro real para no caricaturizar
    vocab = getattr(profile.dialect_markers, "vocabulary_frequencies", {}) or {}
    raw_slang = list(profile.dialect_markers.favorite_slang or [])
    raw_fillers = list(profile.dialect_markers.discourse_fillers or [])
    if vocab and len(vocab) > 5:
        raw_slang = [s for s in raw_slang if vocab.get(s.lower(), 0) > 0]
        raw_fillers = [f for f in raw_fillers if vocab.get(f.lower(), 0) > 0]
    discourse_fillers = _top_markers(raw_fillers, vocab, 8)
    filler_keys = {f.lower() for f in discourse_fillers}
    favorite_slang = _top_markers([s for s in raw_slang if s.lower() not in filler_keys], vocab, 10)
    already_listed = {w.lower() for w in favorite_slang + discourse_fillers}
    distinctive_words = [w for w in distinctive_vocabulary(vocab) if w.lower() not in already_listed]

    # Si no se proveyeron citas textuales explícitas, usar las citas de evidencia del perfil
    if verbatim_quotes is None:
        evidence = [
            eq.quote
            for trait_name in TRAIT_DESCRIPTIONS
            for eq in getattr(profile.big_five, trait_name).evidence_quotes
        ]
        verbatim_quotes = filter_quotes(evidence, 6)

    preferences = getattr(profile, "preferences", None)
    likes = list(preferences.likes) if preferences else []
    dislikes = list(preferences.dislikes) if preferences else []

    triggers = profile.emotional_triggers
    lore = profile.group_lore

    # Perfil técnico solo si las notas o los gustos lo dicen (los hiperfocos del LLM suelen inventar temas técnicos)
    profile_text = " ".join((profile.notes or []) + likes).lower()
    is_tech_profile = any(kw in profile_text for kw in TECH_KEYWORDS)

    def keep(items: Iterable[str]) -> List[str]:
        items = _clean_lore(items or [])
        if is_tech_profile:
            return items
        return [i for i in items if not any(k in i.lower() for k in TECH_BLACKLIST)]

    # Vínculos: traducir handles a nombres y unificar listas solapadas
    social = profile.social_dynamics
    closest = _resolve_names(social.closest_friends if social else [], lookup)[:6]
    teased = _resolve_names(social.teasing_targets if social else [], lookup)[:6]
    close_and_teased = [n for n in closest if n in teased]
    only_close = [n for n in closest if n not in teased]
    only_teased = [n for n in teased if n not in closest]

    interlocutor_ctx = None
    if interlocutor and interlocutor.user_id != profile.user_id:
        handles = {interlocutor.username.lower(), interlocutor.user_id.lower()}
        raw_closest = {n.lower() for n in (social.closest_friends if social else [])}
        raw_teased = {n.lower() for n in (social.teasing_targets if social else [])}
        i_prefs = getattr(interlocutor, "preferences", None)
        interlocutor_ctx = {
            "name": display_label(interlocutor),
            "nicknames": [n for n in interlocutor.nicknames if n != display_label(interlocutor)][:3],
            "is_close": bool(handles & raw_closest),
            "is_teased": bool(handles & raw_teased),
            "likes": list(i_prefs.likes)[:5] if i_prefs else [],
        }

    def with_friend_names(dialogues: Optional[List[Dict[str, str]]]) -> List[Dict[str, str]]:
        out = []
        for d in dialogues or []:
            friend = d.get("friend")
            out.append({**d, "friend": lookup.get(friend.lower(), friend) if friend else None})
        return out

    rendered = _TEMPLATE.render(
        name=display_label(profile),
        username=profile.username,
        nicknames=[n for n in profile.nicknames if n != display_label(profile)],
        notes=profile.notes,
        avg_words=max(3, round(profile.communication_style.avg_words_per_turn)),
        communication_style=profile.communication_style,
        trait_lines=describe_big_five(profile.big_five),
        group_role=profile.group_role,
        temporal_patterns=profile.temporal_patterns,
        favorite_slang=favorite_slang,
        discourse_fillers=discourse_fillers,
        distinctive_words=distinctive_words,
        likes=keep(likes)[:12],
        dislikes=keep(dislikes)[:8],
        hyperfocus=keep(triggers.hyperfocus_topics if triggers else [])[:6],
        tilts=keep(triggers.tilts if triggers else [])[:6],
        activity_initiative=profile.activity_initiative,
        is_tech_profile=is_tech_profile,
        close_and_teased=close_and_teased,
        only_close=only_close,
        only_teased=only_teased,
        interlocutor=interlocutor_ctx,
        inside_jokes=keep(lore.inside_jokes if lore else [])[:8],
        external_entities=keep(lore.external_entities if lore else [])[:10],
        anecdotes=keep(lore.notable_anecdotes if lore else [])[:5],
        verbatim_quotes=verbatim_quotes,
        few_shot_dialogues=with_friend_names(few_shot_dialogues),
        relevant_dialogues=with_friend_names(relevant_dialogues),
    )
    return re.sub(r"\n{3,}", "\n\n", rendered).strip()
