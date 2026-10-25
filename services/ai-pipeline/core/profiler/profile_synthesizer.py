"""
Motor de Síntesis y Actualización Incremental Multisesión (Profile Synthesizer).
Implementa la ecuación de promedio ponderado continuo:
Score_new = ((Score_prev * N) + Score_session) / (N + 1)
Preserva citas históricas de evidencia y vincula muestras de voz limpias (Contrato C).
"""

from __future__ import annotations

import glob
import os
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

from core.contracts.models import (
    ActivityInitiative,
    BigFiveTraits,
    CommunicationStyle,
    DialectMarkers,
    EmotionalTriggers,
    EvidenceQuote,
    GroupLore,
    GroupRole,
    InterlocutorAffinity,
    SessionTranscript,
    SocialDynamics,
    TemporalPatterns,
    TraitEvaluation,
    UserPreferences,
    UserProfile,
)
from core.profiler.gemini_analyzer import GeminiSessionEvaluation
from core.profiler.metrics import ConversationalMetrics, SessionSocialTemporalMetrics
from core.profiler.lexicon_manager import LexiconManager
from core.profiler.preference_cleaner import clean_preferences_dict



BAYESIAN_PRIOR_SCORE = 0.50
BAYESIAN_PRIOR_WEIGHT = 2.0  # Inercia de sesiones virtuales neutras para evitar sesgo por 'mal día'


def compute_session_weight(speaking_seconds: float, turn_count: int) -> float:
    """
    Calcula el factor de peso o representatividad de una sesión (de 0.20 a 1.20)
    según el tiempo hablado y la cantidad de intervenciones.
    Evita que intervenciones fugaces (< 15 seg) o días atípicos pesen lo mismo
    que llamadas completas de 30 o 45 minutos.
    """
    if speaking_seconds <= 15.0 or turn_count <= 2:
        return 0.25
    elif speaking_seconds <= 60.0:
        return 0.50
    elif speaking_seconds <= 180.0:
        return 0.80
    else:
        return round(min(1.20, 0.80 + (speaking_seconds / 600.0) * 0.40), 2)


def running_avg(prev_val: float, new_val: float, n_prev: int, min_alpha: float = 0.05) -> float:
    """
    Calcula el promedio ponderado continuo adaptativo para seguimiento longitudinal (> 1 mes).
    - Primeras sesiones (N < 20): peso proporcional 1/(N+1) para calibración rápida.
    - Sesiones avanzadas (N >= 20): peso acotado en min_alpha (5%) para mantener estabilidad
      sin congelar la capacidad de adaptación a evoluciones sutiles de conducta.
    """
    if n_prev <= 0:
        return new_val
    alpha = max(min_alpha, 1.0 / (n_prev + 1))
    return round((1.0 - alpha) * prev_val + alpha * new_val, 3)


def calculate_accumulated_confidence(
    prev_conf: float,
    new_conf: float,
    n_total: int,
    session_weight: float = 1.0,
) -> float:
    """
    Modela el incremento bayesiano de certeza conforme se acumulan sesiones (> 1 mes):
    Conf(N) satura asintóticamente hacia 0.99 conforme aumenta la muestra de datos observados.
    """
    if n_total <= 1:
        return round(new_conf, 3)
    base = ((prev_conf * (n_total - 1)) + (new_conf * session_weight)) / (n_total - 1 + session_weight)
    # Bonificación por saturación empírica en muestreo longitudinal
    saturation_boost = 0.12 * (1.0 - (0.88 ** (n_total - 1)))
    return round(min(0.99, max(prev_conf, base + saturation_boost)), 3)


def synthesize_trait_initial(
    evaluation_score: float,
    evaluation_confidence: float,
    evidence_quotes: List[str],
    session_id: str,
    session_weight: float = 1.0,
    prior_score: float = BAYESIAN_PRIOR_SCORE,
    prior_weight: float = BAYESIAN_PRIOR_WEIGHT,
) -> TraitEvaluation:
    """
    Inicializa un rasgo Big Five aplicando un Prior Bayesiano Neutro (shrinkage hacia 0.50)
    con inercia previa para blindar al usuario ante 'malos días' o llamadas atípicas en su primera sesión.
    """
    effective_score = round(
        ((prior_score * prior_weight) + (evaluation_score * session_weight)) / (prior_weight + session_weight),
        3,
    )
    effective_conf = round(
        min(0.65, (evaluation_confidence * session_weight) / (prior_weight + session_weight) + 0.15),
        3,
    )
    quotes = merge_evidence_quotes([], evidence_quotes, session_id, max_quotes=10)
    return TraitEvaluation(score=effective_score, confidence=effective_conf, evidence_quotes=quotes)


def synthesize_trait_update(
    prev_t: TraitEvaluation,
    new_score: float,
    new_conf: float,
    new_quotes: List[str],
    session_id: str,
    n_prev: int,
    session_weight: float = 1.0,
    min_alpha: float = 0.05,
    prior_inertia: float = BAYESIAN_PRIOR_WEIGHT,
) -> TraitEvaluation:
    """
    Actualiza un rasgo Big Five aplicando una tasa de aprendizaje adaptativa ponderada por la sesión.
    - Factor de aprendizaje: alpha = session_weight / (prior_inertia + n_prev + session_weight)
    - Amortigua sesiones breves o desvíos extremos transitorios
    - Garantiza plasticidad longitudinal a largo plazo con cota inferior min_alpha (5%)
    """
    effective_n = prior_inertia + n_prev
    alpha = max(min_alpha, min(0.35, session_weight / (effective_n + session_weight)))
    updated_score = round((1.0 - alpha) * prev_t.score + alpha * new_score, 3)
    updated_conf = calculate_accumulated_confidence(
        prev_t.confidence, new_conf, n_prev + 1, session_weight=session_weight
    )
    merged_quotes = merge_evidence_quotes(prev_t.evidence_quotes, new_quotes, session_id, max_quotes=10)
    return TraitEvaluation(score=updated_score, confidence=updated_conf, evidence_quotes=merged_quotes)


def merge_evidence_quotes(
    prev_quotes: List[EvidenceQuote],
    new_quotes_str: List[str],
    session_id: str,
    max_quotes: int = 10,
) -> List[EvidenceQuote]:
    """Combina citas previas con las nuevas citas de la sesión, evitando duplicados (hasta 10 citas)."""
    seen_texts = {q.quote.strip() for q in prev_quotes}
    merged = list(prev_quotes)

    for text in new_quotes_str:
        clean = text.strip()
        if clean and clean not in seen_texts:
            seen_texts.add(clean)
            merged.append(
                EvidenceQuote(
                    quote=clean,
                    session_id=session_id,
                    timestamp=session_id,
                )
            )

    return merged[:max_quotes]


def merge_unique_strings(existing_list: List[str], new_list: List[str], max_items: int = 15) -> List[str]:
    """Combina listas preservando orden y eliminando duplicados case-insensitive."""
    seen = set()
    result = []
    for item in existing_list + new_list:
        clean = item.strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            result.append(clean)
    return result[:max_items]


def filter_verified_slang(slang_list: List[str], vocab: Dict[str, int]) -> List[str]:
    """Descarta modismos o muletillas que no tengan evidencia empírica en el vocabulario real del usuario."""
    if not vocab:
        return []
    verified = []
    for item in slang_list:
        clean = item.strip().lower()
        if not clean:
            continue
        words = re.findall(r"\b[a-záéíóúñüA-ZÁÉÍÓÚÑÜ]+\b", clean)
        if not words:
            continue
        content_words = [w for w in words if w not in ("de", "ni", "al", "en", "lo", "el", "la", "a", "por", "que", "un", "una", "del")]
        if not content_words:
            content_words = words
        # Todas las palabras clave deben tener al menos 1 aparición en el vocabulario real
        if all(vocab.get(w, 0) > 0 for w in content_words):
            verified.append(item)
    return verified


def synthesize_social_dynamics(
    prev_dynamics: Optional[SocialDynamics],
    evaluation: GeminiSessionEvaluation,
    social_temporal_metrics: Optional[SessionSocialTemporalMetrics],
) -> SocialDynamics:
    """Sintetiza la matriz de afinidad con otros miembros y objetivos de chicanas."""
    affinities = dict(prev_dynamics.affinities) if prev_dynamics else {}

    if social_temporal_metrics:
        for p_id, p_info in social_temporal_metrics.peer_interactions.items():
            if p_id in affinities:
                aff = affinities[p_id]
                new_interactions = aff.interaction_count + p_info["interactions"]
                new_replies = aff.reply_count + p_info.get("replies_to", 0)
                score = round(min(0.98, max(0.40, 0.45 + (new_interactions * 0.05))), 2)
                affinities[p_id] = InterlocutorAffinity(
                    user_id=p_id,
                    username=p_info["username"],
                    interaction_count=new_interactions,
                    reply_count=new_replies,
                    affinity_score=score,
                    notes=aff.notes,
                )
            else:
                inter_count = p_info["interactions"]
                score = round(min(0.98, max(0.40, 0.45 + (inter_count * 0.05))), 2)
                affinities[p_id] = InterlocutorAffinity(
                    user_id=p_id,
                    username=p_info["username"],
                    interaction_count=inter_count,
                    reply_count=p_info.get("replies_to", 0),
                    affinity_score=score,
                )

    prev_closest = prev_dynamics.closest_friends if prev_dynamics else []
    prev_teasing = prev_dynamics.teasing_targets if prev_dynamics else []

    closest = merge_unique_strings(prev_closest, evaluation.closest_friends, max_items=6)
    teasing = merge_unique_strings(prev_teasing, evaluation.teasing_targets, max_items=6)

    return SocialDynamics(
        affinities=affinities,
        closest_friends=closest,
        teasing_targets=teasing,
    )


def synthesize_group_lore(
    prev_lore: Optional[GroupLore],
    evaluation: GeminiSessionEvaluation,
) -> GroupLore:
    """Sintetiza chistes internos, entidades externas y anécdotas compartidas."""
    prev_jokes = prev_lore.inside_jokes if prev_lore else []
    prev_entities = prev_lore.external_entities if prev_lore else []
    prev_anecdotes = prev_lore.notable_anecdotes if prev_lore else []

    # Filtrar chistes genéricos que hayan quedado residualmente como 'dar flama'
    clean_prev_jokes = [j for j in prev_jokes if "dar flama" not in j.lower()]
    clean_eval_jokes = [j for j in evaluation.inside_jokes if "dar flama" not in j.lower()]

    return GroupLore(
        inside_jokes=merge_unique_strings(clean_prev_jokes, clean_eval_jokes, max_items=15),
        external_entities=merge_unique_strings(prev_entities, evaluation.external_entities, max_items=15),
        notable_anecdotes=merge_unique_strings(prev_anecdotes, evaluation.notable_anecdotes, max_items=10),
    )


def synthesize_emotional_triggers(
    prev_triggers: Optional[EmotionalTriggers],
    evaluation: GeminiSessionEvaluation,
) -> EmotionalTriggers:
    """Sintetiza disparadores de quejas/tilteo y temas de hiperfoco apasionado."""
    prev_tilts = prev_triggers.tilts if prev_triggers else []
    prev_hyper = prev_triggers.hyperfocus_topics if prev_triggers else []

    return EmotionalTriggers(
        tilts=merge_unique_strings(prev_tilts, evaluation.tilts, max_items=10),
        hyperfocus_topics=merge_unique_strings(prev_hyper, evaluation.hyperfocus_topics, max_items=10),
    )


def synthesize_activity_initiative(
    prev_init: Optional[ActivityInitiative],
    evaluation: GeminiSessionEvaluation,
) -> ActivityInitiative:
    """Sintetiza nivel de iniciativa en juegos y permanencia en la llamada."""
    prev_proposals = prev_init.typical_proposals if prev_init else []
    proposals = merge_unique_strings(prev_proposals, evaluation.typical_proposals, max_items=8)

    is_initiator = (
        evaluation.initiative_level == "iniciador"
        or (prev_init is not None and prev_init.initiative_level == "iniciador")
    )
    init_level = "iniciador" if is_initiator else evaluation.initiative_level

    proposes = (prev_init.proposes_activities if prev_init else False) or evaluation.proposes_activities
    departure = prev_init.departure_pattern if prev_init else "variable"

    return ActivityInitiative(
        initiative_level=init_level,
        proposes_activities=proposes,
        departure_pattern=departure,
        typical_proposals=proposals,
    )


def synthesize_temporal_patterns(
    prev_temporal: Optional[TemporalPatterns],
    evaluation: GeminiSessionEvaluation,
    social_temporal_metrics: Optional[SessionSocialTemporalMetrics],
) -> TemporalPatterns:
    """Sintetiza cronotipo, horarios pico y comportamiento de madrugada."""
    prev_peaks = prev_temporal.peak_hours if prev_temporal else []
    new_peaks = [social_temporal_metrics.hour_category] if social_temporal_metrics else []
    peaks = merge_unique_strings(prev_peaks, new_peaks, max_items=4)

    cronotype = prev_temporal.cronotype if prev_temporal else "vespertino"
    if social_temporal_metrics:
        h = social_temporal_metrics.session_hour
        if 0 <= h < 6:
            cronotype = "noctambulo"
        elif 6 <= h < 14:
            cronotype = "madrugador"
        else:
            cronotype = "vespertino"

    attitude = evaluation.late_night_attitude or (prev_temporal.late_night_attitude if prev_temporal else None)

    return TemporalPatterns(
        cronotype=cronotype,
        peak_hours=peaks,
        late_night_attitude=attitude,
    )


def synthesize_preferences(
    prev_preferences: Optional[UserPreferences],
    evaluation: GeminiSessionEvaluation,
) -> UserPreferences:
    """
    Sintetiza de forma acumulativa y longitudinal los gustos (likes) y aversiones (dislikes).
    Limpia ruido, fragmentos de oraciones y elimina contradicciones.
    """
    prev_likes = prev_preferences.likes if prev_preferences else []
    prev_dislikes = prev_preferences.dislikes if prev_preferences else []

    new_likes = getattr(evaluation, "likes", []) or []
    new_dislikes = getattr(evaluation, "dislikes", []) or []

    # Combinar preservando historial
    raw_combined_likes = merge_unique_strings(prev_likes, new_likes, max_items=25)
    raw_combined_dislikes = merge_unique_strings(prev_dislikes, new_dislikes, max_items=25)

    # Si un nuevo gusto/disgusto explícito contradice uno anterior, priorizar lo más reciente
    new_likes_lower = {l.lower() for l in new_likes}
    new_dislikes_lower = {d.lower() for d in new_dislikes}

    interm_likes = [l for l in raw_combined_likes if l.lower() not in new_dislikes_lower]
    interm_dislikes = [d for d in raw_combined_dislikes if d.lower() not in new_likes_lower]

    # Sanitización y normalización estricta de entidades
    clean_likes, clean_dislikes = clean_preferences_dict(interm_likes, interm_dislikes, max_items=20)

    return UserPreferences(
        likes=clean_likes,
        dislikes=clean_dislikes,
    )


class ProfileSynthesizer:
    def __init__(self, storage_dir: str):
        self.storage_dir = os.path.abspath(storage_dir)
        self.profiles_dir = os.path.join(self.storage_dir, "profiles")
        self.clean_samples_dir = os.path.join(self.storage_dir, "clean_samples")
        os.makedirs(self.profiles_dir, exist_ok=True)
        self.lexicon_mgr = LexiconManager(self.storage_dir)

    def load_existing_profile(self, user_id: str) -> Optional[UserProfile]:
        """Carga el perfil acumulado previo si existe en disco."""
        profile_path = os.path.join(self.profiles_dir, user_id, "profile.json")
        if not os.path.exists(profile_path):
            return None
        with open(profile_path, "r", encoding="utf-8") as f:
            return UserProfile.model_validate_json(f.read())

    def get_user_cumulative_words(self, user_id: str) -> int:
        """Obtiene la cantidad total histórica de palabras registradas para el usuario en SQLite si existe."""
        db_path = os.path.join(self.storage_dir, "profiler.db")
        if os.path.exists(db_path):
            try:
                import sqlite3
                conn = sqlite3.connect(db_path)
                res = conn.execute("SELECT SUM(words_count) FROM session_participants WHERE user_id = ?", (user_id,)).fetchone()
                conn.close()
                if res and res[0] is not None:
                    return int(res[0])
            except Exception:
                pass
        return 0

    def discover_clean_samples(self, user_id: str) -> List[str]:
        """Detecta muestras de voz limpias disponibles en storage/clean_samples/<user_id>/."""
        user_samples_dir = os.path.join(self.clean_samples_dir, user_id)
        if not os.path.exists(user_samples_dir):
            return []
        wav_files = glob.glob(os.path.join(user_samples_dir, "*.wav"))
        rel_paths = [os.path.relpath(p, self.storage_dir).replace("\\", "/") for p in wav_files]
        return sorted(rel_paths)

    def synthesize_profile(
        self,
        user_id: str,
        username: str,
        session_id: str,
        session_metrics: ConversationalMetrics,
        evaluation: GeminiSessionEvaluation,
        social_temporal_metrics: Optional[SessionSocialTemporalMetrics] = None,
    ) -> UserProfile:
        """
        Sintetiza la evaluación de una sesión con el historial acumulado del usuario.
        """
        existing = self.load_existing_profile(user_id)
        clean_samples = self.discover_clean_samples(user_id)
        now = datetime.now(timezone.utc)

        # Actualizar y preservar registro organizado de léxico (storage/profiles/<user_id>/lexicon.json)
        lex_data = self.lexicon_mgr.load_lexicon(user_id)
        current_vocab = dict(lex_data.get("vocabulary", {}))
        if not current_vocab and existing and getattr(existing.dialect_markers, "vocabulary_frequencies", None):
            current_vocab = dict(existing.dialect_markers.vocabulary_frequencies)

        session_vocab = getattr(session_metrics, "session_vocabulary", {}) or {}
        for word, count in session_vocab.items():
            current_vocab[word] = current_vocab.get(word, 0) + count

        sorted_vocab = dict(sorted(current_vocab.items(), key=lambda item: item[1], reverse=True))
        total_unique_words = len(sorted_vocab)
        
        # Base acumulada histórica de palabras para evitar reinicios o desincronizaciones
        db_words = self.get_user_cumulative_words(user_id)
        existing_words = getattr(existing, "total_words_spoken", 0) if existing else 0
        lex_words = int(lex_data.get("total_words_spoken", 0)) if lex_data else 0
        base_accum = max(db_words, existing_words, lex_words)
        raw_words_spoken = base_accum + session_metrics.total_words

        self.lexicon_mgr.save_lexicon(user_id, {
            "user_id": user_id,
            "username": username,
            "total_words_spoken": raw_words_spoken if raw_words_spoken > 0 else sum(sorted_vocab.values()),
            "total_unique_words": total_unique_words,
            "vocabulary_words_count": sum(sorted_vocab.values()),
            "last_updated": now.isoformat(),
            "vocabulary": sorted_vocab,
        })

        session_weight = compute_session_weight(session_metrics.total_speaking_seconds, session_metrics.turn_count)

        if existing is None:
            # Caso 1: Primera sesión analizada para este usuario (N = 0 -> N = 1)
            # Se aplica Prior Bayesiano Neutro para evitar sesgo por 'mal día' en la primera sesión
            big_five = BigFiveTraits(
                openness=synthesize_trait_initial(
                    evaluation.openness_score,
                    evaluation.openness_confidence,
                    evaluation.openness_evidence,
                    session_id,
                    session_weight=session_weight,
                ),
                conscientiousness=synthesize_trait_initial(
                    evaluation.conscientiousness_score,
                    evaluation.conscientiousness_confidence,
                    evaluation.conscientiousness_evidence,
                    session_id,
                    session_weight=session_weight,
                ),
                extraversion=synthesize_trait_initial(
                    evaluation.extraversion_score,
                    evaluation.extraversion_confidence,
                    evaluation.extraversion_evidence,
                    session_id,
                    session_weight=session_weight,
                ),
                agreeableness=synthesize_trait_initial(
                    evaluation.agreeableness_score,
                    evaluation.agreeableness_confidence,
                    evaluation.agreeableness_evidence,
                    session_id,
                    session_weight=session_weight,
                ),
                neuroticism=synthesize_trait_initial(
                    evaluation.neuroticism_score,
                    evaluation.neuroticism_confidence,
                    evaluation.neuroticism_evidence,
                    session_id,
                    session_weight=session_weight,
                ),
            )

            comm_style = CommunicationStyle(
                avg_words_per_turn=session_metrics.avg_words_per_turn,
                cadence=session_metrics.cadence,
                interruption_ratio=session_metrics.interruption_ratio,
                humor_type=evaluation.humor_type,
            )

            group_role = GroupRole(
                primary_role=evaluation.primary_role,
                description=evaluation.role_description,
                conflict_style=evaluation.conflict_style,
            )



            verified_slang = filter_verified_slang(list(dict.fromkeys(evaluation.favorite_slang)), sorted_vocab)
            verified_fillers = filter_verified_slang(list(dict.fromkeys(evaluation.discourse_fillers)), sorted_vocab)

            dialect_markers = DialectMarkers(
                rioplatense_frequency=evaluation.rioplatense_frequency,
                favorite_slang=verified_slang,
                discourse_fillers=verified_fillers,
                vocabulary_frequencies=sorted_vocab,
            )

            social_dyn = synthesize_social_dynamics(None, evaluation, social_temporal_metrics)
            group_lore = synthesize_group_lore(None, evaluation)
            emot_triggers = synthesize_emotional_triggers(None, evaluation)
            activity_init = synthesize_activity_initiative(None, evaluation)
            temp_patterns = synthesize_temporal_patterns(None, evaluation, social_temporal_metrics)
            preferences = synthesize_preferences(None, evaluation)

            profile = UserProfile(
                version="1.0.0",
                user_id=user_id,
                username=username,
                last_updated=now,
                total_sessions_analyzed=1,
                total_speaking_seconds=round(session_metrics.total_speaking_seconds, 2),
                total_unique_words=total_unique_words,
                total_words_spoken=raw_words_spoken if raw_words_spoken > 0 else sum(sorted_vocab.values()),
                big_five=big_five,
                communication_style=comm_style,
                group_role=group_role,
                dialect_markers=dialect_markers,
                clean_voice_samples=clean_samples,
                social_dynamics=social_dyn,
                group_lore=group_lore,
                emotional_triggers=emot_triggers,
                activity_initiative=activity_init,
                temporal_patterns=temp_patterns,
                preferences=preferences,
            )
        else:
            # Caso 2: Sesión N (actualización incremental continua)
            n_prev = existing.total_sessions_analyzed

            # 1. Big Five ponderado con amortiguación bayesiana por sesión y saturación de certeza
            big_five = BigFiveTraits(
                openness=synthesize_trait_update(
                    existing.big_five.openness,
                    evaluation.openness_score,
                    evaluation.openness_confidence,
                    evaluation.openness_evidence,
                    session_id,
                    n_prev,
                    session_weight=session_weight,
                ),
                conscientiousness=synthesize_trait_update(
                    existing.big_five.conscientiousness,
                    evaluation.conscientiousness_score,
                    evaluation.conscientiousness_confidence,
                    evaluation.conscientiousness_evidence,
                    session_id,
                    n_prev,
                    session_weight=session_weight,
                ),
                extraversion=synthesize_trait_update(
                    existing.big_five.extraversion,
                    evaluation.extraversion_score,
                    evaluation.extraversion_confidence,
                    evaluation.extraversion_evidence,
                    session_id,
                    n_prev,
                    session_weight=session_weight,
                ),
                agreeableness=synthesize_trait_update(
                    existing.big_five.agreeableness,
                    evaluation.agreeableness_score,
                    evaluation.agreeableness_confidence,
                    evaluation.agreeableness_evidence,
                    session_id,
                    n_prev,
                    session_weight=session_weight,
                ),
                neuroticism=synthesize_trait_update(
                    existing.big_five.neuroticism,
                    evaluation.neuroticism_score,
                    evaluation.neuroticism_confidence,
                    evaluation.neuroticism_evidence,
                    session_id,
                    n_prev,
                    session_weight=session_weight,
                ),
            )

            # 2. Métricas comunicativas ponderadas
            avg_words = running_avg(existing.communication_style.avg_words_per_turn, session_metrics.avg_words_per_turn, n_prev)
            interruption = running_avg(existing.communication_style.interruption_ratio, session_metrics.interruption_ratio, n_prev)

            comm_style = CommunicationStyle(
                avg_words_per_turn=avg_words,
                cadence=session_metrics.cadence,  # Cadencia observada recientemente
                interruption_ratio=interruption,
                humor_type=evaluation.humor_type,
            )

            # 3. Rol grupal
            group_role = GroupRole(
                primary_role=evaluation.primary_role,
                description=evaluation.role_description,
                conflict_style=evaluation.conflict_style,
            )

            # 4. Dialecto ponderado, unión de jergas y acumulación de idiolecto
            rioplatense_freq = running_avg(existing.dialect_markers.rioplatense_frequency, evaluation.rioplatense_frequency, n_prev)
            merged_slang = list(dict.fromkeys(existing.dialect_markers.favorite_slang + evaluation.favorite_slang))
            merged_fillers = list(dict.fromkeys(existing.dialect_markers.discourse_fillers + evaluation.discourse_fillers))



            verified_slang = filter_verified_slang(merged_slang, sorted_vocab)
            verified_fillers = filter_verified_slang(merged_fillers, sorted_vocab)

            dialect_markers = DialectMarkers(
                rioplatense_frequency=rioplatense_freq,
                favorite_slang=verified_slang,
                discourse_fillers=verified_fillers,
                vocabulary_frequencies=sorted_vocab,
            )

            # 5. Muestras combinadas
            all_samples = sorted(list(set(existing.clean_voice_samples + clean_samples)))

            # 6. Nuevas dimensiones comportamentales
            social_dyn = synthesize_social_dynamics(existing.social_dynamics, evaluation, social_temporal_metrics)
            group_lore = synthesize_group_lore(existing.group_lore, evaluation)
            emot_triggers = synthesize_emotional_triggers(existing.emotional_triggers, evaluation)
            activity_init = synthesize_activity_initiative(existing.activity_initiative, evaluation)
            temp_patterns = synthesize_temporal_patterns(existing.temporal_patterns, evaluation, social_temporal_metrics)
            preferences = synthesize_preferences(getattr(existing, "preferences", None), evaluation)

            profile = UserProfile(
                version="1.0.0",
                user_id=user_id,
                username=username,
                display_name=existing.display_name,
                nicknames=existing.nicknames,
                notes=existing.notes,
                last_updated=now,
                total_sessions_analyzed=n_prev + 1,
                total_speaking_seconds=round(existing.total_speaking_seconds + session_metrics.total_speaking_seconds, 2),
                total_unique_words=total_unique_words,
                total_words_spoken=raw_words_spoken if raw_words_spoken > 0 else sum(sorted_vocab.values()),
                big_five=big_five,
                communication_style=comm_style,
                group_role=group_role,
                dialect_markers=dialect_markers,
                clean_voice_samples=all_samples,
                social_dynamics=social_dyn,
                group_lore=group_lore,
                emotional_triggers=emot_triggers,
                activity_initiative=activity_init,
                temporal_patterns=temp_patterns,
                preferences=preferences,
            )

        # Guardado atómico en storage/profiles/<user_id>/profile.json
        user_dir = os.path.join(self.profiles_dir, user_id)
        os.makedirs(user_dir, exist_ok=True)
        dest_file = os.path.join(user_dir, "profile.json")
        profile.save_atomic(dest_file)

        return profile
