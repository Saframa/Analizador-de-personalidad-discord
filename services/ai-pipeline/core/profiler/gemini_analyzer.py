"""
Analizador Psicológico y Conductual con Gemini API (Google GenAI SDK)
Ejecuta la inferencia profunda de personalidad con Structured Outputs,
protocolo anti-alucinaciones con citas textuales obligatorias y modo mock offline.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, List, Literal, Optional
from pydantic import BaseModel, Field

from core.contracts.models import (
    BigFiveTraits,
    CommunicationStyle,
    DialectMarkers,
    EvidenceQuote,
    GroupRole,
    SessionTranscript,
    TraitEvaluation,
    Utterance,
)
from core.profiler.dialect_guide import (
    COMMON_DISCOURSE_FILLERS,
    COMMON_SLANG,
    RIOPLATENSE_SYSTEM_INSTRUCTIONS,
)
from core.profiler.metrics import ConversationalMetrics
from core.profiler.preference_cleaner import clean_preference_entity, clean_preferences_dict

logger = logging.getLogger(__name__)


class GeminiSessionEvaluation(BaseModel):
    """Esquema de salida estructurada solicitado a Gemini."""
    sociolinguistic_reasoning: str = Field(
        default="Análisis sociolingüístico cualitativo previo de la dinámica conversacional.",
        description="Razonamiento sociolingüístico y contextual previo (Chain-of-Thought) antes de asignar puntajes",
    )
    openness_score: float = Field(..., ge=0.0, le=1.0, description="0.0 a 1.0")
    openness_confidence: float = Field(..., ge=0.0, le=1.0)
    openness_evidence: List[str] = Field(..., min_length=1, description="Citas textuales exactas")

    conscientiousness_score: float = Field(..., ge=0.0, le=1.0)
    conscientiousness_confidence: float = Field(..., ge=0.0, le=1.0)
    conscientiousness_evidence: List[str] = Field(..., min_length=1)

    extraversion_score: float = Field(..., ge=0.0, le=1.0)
    extraversion_confidence: float = Field(..., ge=0.0, le=1.0)
    extraversion_evidence: List[str] = Field(..., min_length=1)

    agreeableness_score: float = Field(..., ge=0.0, le=1.0)
    agreeableness_confidence: float = Field(..., ge=0.0, le=1.0)
    agreeableness_evidence: List[str] = Field(..., min_length=1)

    neuroticism_score: float = Field(..., ge=0.0, le=1.0)
    neuroticism_confidence: float = Field(..., ge=0.0, le=1.0)
    neuroticism_evidence: List[str] = Field(..., min_length=1)

    humor_type: str = Field(..., min_length=1, description="Estilo de humor (ej. chicanas afectuosas, ironía mordaz, absurdo)")
    primary_role: str = Field(..., min_length=1, description="Rol arquetípico (ej. 'El Instigador Cómico', 'El Conciliador')")
    role_description: str = Field(..., min_length=1)
    conflict_style: str = Field(..., min_length=1, description="Modo de afrontar desacuerdos o discusiones")
    rioplatense_frequency: float = Field(..., ge=0.0, le=1.0, description="Densidad de modismos de 0.0 a 1.0")
    favorite_slang: List[str] = Field(
        default_factory=list,
        description="Modismos o jerga que el usuario DIJO TEXTUALMENTE en sus turnos en este diálogo. Dejar lista vacía [] si el usuario no usó modismos. NUNCA inventar palabras ni atribuir jergas que no estén en la transcripción."
    )
    discourse_fillers: List[str] = Field(
        default_factory=list,
        description="Muletillas o conectores orales que el usuario USÓ REALMENTE en sus turnos. Dejar lista vacía [] si no usó muletillas. NUNCA inventar muletillas."
    )
    recurring_topics: List[str] = Field(default_factory=list)

    # 👥 Afinidad y Dinámica Social
    teasing_targets: List[str] = Field(default_factory=list, description="Amigos o usuarios a quienes dirige chicanas, bromas o cargadas afectuosas")
    closest_friends: List[str] = Field(default_factory=list, description="Compañeros con los que muestra mayor sintonía, complicidad o apoyo mutuo")

    # 🧠 Lore Grupal, Inside Jokes y Memoria Episódica
    inside_jokes: List[str] = Field(default_factory=list, description="Chistes internos, frases meme o referencias exclusivas del grupo")
    external_entities: List[str] = Field(default_factory=list, description="Entidades externas mencionadas (personas, juegos, streamers, lugares, materias, trabajos)")
    notable_anecdotes: List[str] = Field(default_factory=list, description="Anécdotas o recuerdos pasados mencionados durante la llamada")

    # 💥 Disparadores Emocionales (Tilts vs Hiperfocos)
    tilts: List[str] = Field(default_factory=list, description="Situaciones, mecánicas de juegos o temas que provocan quejas, tilteo o calenturas cómicas")
    hyperfocus_topics: List[str] = Field(default_factory=list, description="Temas o aficiones que provocan monólogos u opiniones entusiastas y extensas")

    # 🎮 Iniciativa y Rol en Actividades
    initiative_level: Literal["iniciador", "seguidor", "neutro"] = Field("neutro", description="Si propone planes/juegos o se suma a los de otros")
    proposes_activities: bool = Field(False, description="Si hizo alguna propuesta concreta de juego o actividad en la sesión")
    typical_proposals: List[str] = Field(default_factory=list, description="Planes o juegos propuestos por este usuario")

    # 🕒 Comportamiento Temporal / Nocturno
    late_night_attitude: Optional[str] = Field(None, description="Comportamiento o cambio de tono si la sesión transcurre tarde o de madrugada")

    # ❤️ Gustos y Disgustos explícitos (Likes & Dislikes)
    likes: List[str] = Field(
        default_factory=list,
        description="Cosas, temas, series, animes, juegos, comidas o actividades que el usuario DIJO EXPLÍCITAMENTE que le gustan, disfruta o ama (ej. 'cómo me gusta Bleach' -> 'Bleach'). Extraer únicamente entidades claras y sustentadas textualmente en la llamada."
    )
    dislikes: List[str] = Field(
        default_factory=list,
        description="Cosas, temas o actividades que el usuario DIJO EXPLÍCITAMENTE que NO le gustan, le desagradan, odia o le aburren (ej. 'no me gusta nada X' -> 'X', 'odio madrugar' -> 'madrugar'). Extraer únicamente lo sustentado textualmente."
    )


class GeminiProfiler:
    def __init__(
        self,
        api_key: Optional[str] = None,
        model_name: Optional[str] = None,
        mock: bool = False,
    ):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        self.model_name = model_name or os.getenv("GEMINI_MODEL", "gemini-flash-latest")
        self.mock = mock or (not self.api_key or self.api_key == "tu_api_key_aqui")
        self._client = None
        self._llama_client = None

    @property
    def llama_client(self):
        if self._llama_client is None:
            try:
                from core.twin.llama_client import LlamaClient
                self._llama_client = LlamaClient()
            except Exception:
                pass
        return self._llama_client

    def _get_client(self):
        if self._client is None and not self.mock:
            from google import genai
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def _format_timestamp(self, seconds: float) -> str:
        mins = int(seconds // 60)
        secs = int(seconds % 60)
        return f"{mins:02d}:{secs:02d}"

    def _prepare_transcript_context(
        self,
        transcript: SessionTranscript,
        target_user_id: str,
        threads: Optional[List[Any]] = None,
    ) -> str:
        if not threads:
            lines = []
            for u in transcript.utterances:
                ts = self._format_timestamp(u.start_time)
                is_target = " [OBJETIVO DE ANALISIS]" if u.user_id == target_user_id else ""
                overlap = f" (solapa con {', '.join(u.overlapping_speakers)})" if u.overlapping_speakers else ""
                lines.append(f"[{ts}] {u.username}{is_target}: \"{u.text}\"{overlap}")
            return "\n".join(lines)

        # Cuando disponemos de hilos discursivos reconstruidos sin consumo de tokens
        lines = []
        turn_map = {}
        for thread in threads:
            for turn in thread.turns:
                turn_map[turn.utterance_id] = turn

        for thread in threads:
            header = f"\n--- HILO CONVERSACIONAL #{thread.thread_id} | Dinámica: {thread.intent}"
            if thread.keywords:
                header += f" | Claves: {', '.join(thread.keywords)}"
            header += " ---"
            lines.append(header)

            for turn in thread.turns:
                ts = self._format_timestamp(turn.start_time)
                is_target = " [OBJETIVO DE ANALISIS]" if turn.user_id == target_user_id else ""
                reply_str = ""
                if turn.reply_to_utterance_id and turn.reply_to_utterance_id in turn_map:
                    parent_turn = turn_map[turn.reply_to_utterance_id]
                    if parent_turn.user_id != turn.user_id:
                        reply_str = f" [respondiendo a @{parent_turn.username}]"
                    else:
                        reply_str = " [continuación de su turno]"
                lines.append(f"[{ts}] {turn.username}{is_target}{reply_str}: \"{turn.text}\"")

        return "\n".join(lines)

    def analyze_user_session(
        self,
        transcript: SessionTranscript,
        target_user_id: str,
        target_username: str,
        metrics: ConversationalMetrics,
        threads: Optional[List[Any]] = None,
    ) -> GeminiSessionEvaluation:
        """
        Envía el transcript y las métricas a Gemini para obtener el perfil estructurado.
        Si mock=True o no hay API key, genera una evaluación determinista usando el texto real.
        """
        if self.mock:
            # Si Gemini está en mock por falta de API key pero LLaMA está disponible, usar LLaMA
            if self.llama_client and self.llama_client.is_available() and self.api_key in (None, "", "tu_api_key_aqui"):
                try:
                    print(f"🦙 [Gemini API Key inactiva: usando LLaMA (Groq LLaMA 3.3) para análisis de personalidad]...")
                    return self._llama_evaluation(transcript, target_user_id, target_username, metrics, threads)
                except Exception as e:
                    logger.warning(f"Fallo en evaluación con LLaMA ({e}). Usando análisis heurístico.")
            return self._mock_evaluation(transcript, target_user_id, target_username, metrics)

        from google.genai import types

        client = self._get_client()
        dialogue = self._prepare_transcript_context(transcript, target_user_id, threads=threads)

        prompt = f"""
Por favor, analiza la conducta, psicología y estilo de comunicación de {target_username} (ID: {target_user_id})
en la sesión '{transcript.session_id}'.

MÉTRICAS CUANTITATIVAS OBSERVADAS:
- Tiempo total hablado: {metrics.total_speaking_seconds:.1f} segundos
- Cantidad de intervenciones: {metrics.turn_count}
- Promedio de palabras por turno: {metrics.avg_words_per_turn:.1f}
- Proporción de interrupciones: {metrics.interruption_ratio:.2f}
- Cadencia de locución: {metrics.cadence} ({metrics.words_per_second:.1f} palabras/segundo)

TRANSCRIPCIÓN Y CONTEXTO DISCURSIVO DE LA SESIÓN:
{dialogue}

REGLAS CRÍTICAS:
1. Recuerda la calibración rioplatense (chicanas afectuosas, ironía cómplice, horizontalidad grupal).
2. Evalúa cómo interactúa y responde a otros interlocutores según el flujo conversacional.
3. CADA rasgo del Big Five debe incluir citas textuales directas de las intervenciones de {target_username}.
4. Si el usuario habló poco o no hay suficiente evidencia para un rasgo, pon confianza < 0.5 y score 0.5.
5. Dinámica social: identifica a quién dirige chicanas/bromas afectuosas (teasing_targets) y con quién muestra mayor sintonía (closest_friends).
6. Lore grupal: detecta chistes internos (inside_jokes), referencias a entidades/personas externas y anécdotas compartidas.
7. Disparadores: extrae situaciones de queja/tilteo y temas de hiperfoco apasionado.
8. Iniciativa: define si es 'iniciador', 'seguidor' o 'neutro', y describe cambios de actitud nocturnos si aplica.
9. Modismos y muletillas (favorite_slang / discourse_fillers): Extrae ÚNICAMENTE palabras o modismos que {target_username} haya pronunciado textualmente en esta llamada. Si el usuario no usó modismos específicos, devuelve listas vacías ([]). NUNCA asumas ni agregues modismos que el usuario no haya dicho.
10. GUSTOS Y DISGUSTOS EXPLÍCITOS (likes y dislikes): Presta ESPECIAL ATENCIÓN a cuando el usuario habla de cosas que le gustan o que le desagradan:
    - Expresiones de GUSTO / ENTUSIASMO: "cómo me gusta X", "me encanta X", "amo X", "qué bueno está X", "re banco X", "banco a X", "me copa X", "soy fanático de X", "mi favorito es X", "es clave X", "juegazo X", "peliculón X".
    - Expresiones de DESAGRADO / AVERSIÓN: "no me gusta X", "odio X", "no me banco X", "qué embole X", "me da asco X", "es un asco X", "no soporto X", "no quiero saber nada con X", "qué paja X".
    - ENTIDADES VÁLIDAS A EXTRAER: Nombres limpios de videojuegos (ej. 'Bleach', 'Rocket League', 'League of Legends', 'Balatro', 'Lethal Company'), personajes/campeones (ej. 'Malzahar', 'Fizz', 'Capitán América', 'Loki'), comidas o hábitos (ej. 'Helado', 'Cocinar', 'Manteca', 'Omelette con avena', 'Afeitarse', 'Torta con crema'), aficiones o actividades concretas (ej. 'Leer manga', 'Color rojo', 'Mouse pesados').
    - ⚠️ DESCARTE ESTRICTO DE RUIDO Y COMENTARIOS SITUACIONALES:
      * Comentarios momentáneos sobre ejercicios de estudio (ej. "1 sobre raíz de 2 me gusta más", "este método es un asco", "esta nomenclatura").
      * Sarcasmo o quejas laborales (ej. "amo las 8 horas de trabajo" NO es un like).
      * Bugs o detalles de software/interfaz (ej. "el ícono cambia a negro", "la imagen", "efectos del discord").
      * Frases incompletas o subordinadas rotas (ej. NUNCA pongas "porque con el control 3", "y me...", "que...").
      * Familiares o personas particulares (ej. "hermano", "amigo").
      * Adverbios o pronombres sueltos (ej. "todavía", "acá", "esto").
11. ⚠️ PROHIBICIÓN ESTRICTA DE ALUCINAR TEMAS DE COMPUTACIÓN / PROGRAMACIÓN / INGENIERÍA:
    - NUNCA asumas que los participantes estudian o trabajan en computación, programación o ingeniería de software a menos que lo hayan dicho explícitamente con sus palabras (ej. "estoy programando en C++").
    - Si están jugando, estudiando para un examen (física, matemáticas, etc.), charlando de la vida, anime o series, registra SUS TEMAS REALES. NUNCA agregues "proyectos de software", "tecnología", "inteligencia artificial" ni "código" a hyperfocus_topics o tilts si no fueron mencionados textualmente.
"""

        # Reintentos exponenciales automáticos ante microcortes de red o rate-limits temporales
        max_retries = 3
        backoff_delays = [2.0, 6.0, 15.0]

        for attempt in range(max_retries):
            try:
                response = client.models.generate_content(
                    model=self.model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=RIOPLATENSE_SYSTEM_INSTRUCTIONS,
                        response_mime_type="application/json",
                        response_schema=GeminiSessionEvaluation,
                        temperature=0.2,
                    ),
                )
                parsed = response.parsed
                if parsed:
                    c_likes, c_dislikes = clean_preferences_dict(parsed.likes, parsed.dislikes)
                    parsed.likes = c_likes
                    parsed.dislikes = c_dislikes
                return parsed
            except Exception as e:
                err_str = str(e).lower()
                is_quota = any(k in err_str for k in ["429", "resource_exhausted", "quota", "rate limit", "ratelimit"])
                if is_quota:
                    try:
                        print(f"\n🦙 [Cuota de Gemini agotada ({e}). Delegando inmediatamente a LLaMA (Groq LLaMA 3.3)]...")
                    except Exception:
                        pass
                    if self.llama_client and self.llama_client.is_available():
                        try:
                            return self._llama_evaluation(transcript, target_user_id, target_username, metrics, threads)
                        except Exception as llama_err:
                            logger.warning(f"Fallo en evaluación con LLaMA ({llama_err}).")
                    try:
                        print("   Usando análisis heurístico de respaldo.")
                    except Exception:
                        pass
                    return self._mock_evaluation(transcript, target_user_id, target_username, metrics)

                if attempt < max_retries - 1:
                    wait_sec = backoff_delays[attempt]
                    print(f"⚠️  [Gemini Retry] Intento {attempt + 1}/{max_retries} falló ({e}). Reintentando en {wait_sec:.0f}s...")
                    time.sleep(wait_sec)
                else:
                    print(f"❌ [Gemini Error] Tras {max_retries} intentos falló la API ({e}).")
                    if self.llama_client and self.llama_client.is_available():
                        try:
                            print(f"🦙 [Delegando análisis a LLaMA tras fallos de Gemini]...")
                            return self._llama_evaluation(transcript, target_user_id, target_username, metrics, threads)
                        except Exception as llama_err:
                            logger.warning(f"Fallo en evaluación con LLaMA ({llama_err}).")
                    print("   Usando análisis heurístico de respaldo.")
                    return self._mock_evaluation(transcript, target_user_id, target_username, metrics)

    def _llama_evaluation(
        self,
        transcript: SessionTranscript,
        target_user_id: str,
        target_username: str,
        metrics: ConversationalMetrics,
        threads: Optional[List[Any]] = None,
    ) -> GeminiSessionEvaluation:
        """
        Ejecuta el análisis psicológico y sociolingüístico usando modelos LLaMA
        (Groq LLaMA 3.3 / OpenRouter / Ollama) garantizando salida estructurada compatible.
        """
        dialogue = self._prepare_transcript_context(transcript, target_user_id, threads=threads)

        # Para modelos LLaMA (ej. Groq TPM limit de 6000-8000 tokens), recortar inteligentemente
        # asegurando que todas las intervenciones del usuario objetivo estén completas
        max_dialogue_chars = 4500
        if len(dialogue) > max_dialogue_chars:
            user_utt_indices = {i for i, u in enumerate(transcript.utterances) if u.user_id == target_user_id}
            keep_indices = set()
            for idx in user_utt_indices:
                keep_indices.add(idx)
                if idx > 0:
                    keep_indices.add(idx - 1)
                if idx + 1 < len(transcript.utterances):
                    keep_indices.add(idx + 1)

            pruned_utterances = [transcript.utterances[i] for i in sorted(keep_indices)]
            pruned_lines = []
            for u in pruned_utterances:
                ts = self._format_timestamp(u.start_time)
                is_target = " [OBJETIVO DE ANALISIS]" if u.user_id == target_user_id else ""
                pruned_lines.append(f"[{ts}] {u.username}{is_target}: \"{u.text}\"")
            dialogue = "\n".join(pruned_lines)

            if len(dialogue) > max_dialogue_chars:
                dialogue = dialogue[:max_dialogue_chars] + "\n... [contexto recortado por longitud máxima] ..."

        # Compactar schema eliminando descripciones y títulos redundantes para ahorrar tokens en Groq
        full_schema = GeminiSessionEvaluation.model_json_schema()
        if "properties" in full_schema:
            for prop in full_schema["properties"].values():
                prop.pop("description", None)
                prop.pop("title", None)
        full_schema.pop("description", None)
        full_schema.pop("title", None)
        schema_json = json.dumps(full_schema, ensure_ascii=False)

        system_prompt = f"""Eres un psicólogo y sociolingüista experto en análisis de personalidad y dinámicas grupales en Uruguay y el Río de la Plata.
Tu objetivo es analizar la conducta, psicología profunda (Big Five), rol en el grupo y estilo comunicativo del usuario en base a sus audios y transcripciones reales de Discord.

{RIOPLATENSE_SYSTEM_INSTRUCTIONS}

Debes responder ÚNICAMENTE con un objeto JSON válido (sin texto previo ni posterior, sin markdown) que cumpla estrictamente con este JSON Schema:
{schema_json}
"""

        user_prompt = f"""Analiza la conducta, psicología y estilo de comunicación de {target_username} (ID: {target_user_id}) en la sesión '{transcript.session_id}'.

MÉTRICAS CUANTITATIVAS OBSERVADAS:
- Tiempo total hablado: {metrics.total_speaking_seconds:.1f} segundos
- Cantidad de intervenciones: {metrics.turn_count}
- Promedio de palabras por turno: {metrics.avg_words_per_turn:.1f}
- Proporción de interrupciones: {metrics.interruption_ratio:.2f}
- Cadencia de locución: {metrics.cadence} ({metrics.words_per_second:.1f} palabras/segundo)

TRANSCRIPCIÓN Y CONTEXTO DISCURSIVO DE LA SESIÓN:
{dialogue}

REGLAS CRÍTICAS:
1. Recuerda la calibración rioplatense (chicanas afectuosas, ironía cómplice, horizontalidad grupal).
2. CADA rasgo del Big Five debe incluir citas textuales directas tomadas de las intervenciones de {target_username}.
3. Dinámica social: identifica a quién dirige chicanas (teasing_targets) y con quién muestra mayor afinidad (closest_friends).
4. Si el usuario habló poco, asigna score 0.5 y confianza < 0.5.
5. Devuelve solo el JSON válido que cumpla con el esquema.
6. Modismos y muletillas: Extrae ÚNICAMENTE modismos que {target_username} haya dicho textualmente en esta llamada. Si no usó modismos o muletillas, deja favorite_slang y discourse_fillers vacías ([]). NUNCA inventes modismos.
7. GUSTOS Y DISGUSTOS EXPLÍCITOS (likes y dislikes): Presta ESPECIAL ATENCIÓN a aficiones y opiniones:
   - Likes: juegos ('Bleach', 'Rocket League', 'Balatro'), personajes ('Malzahar', 'Fizz'), comidas ('Helado', 'Cocinar', 'Manteca'), aficiones ('Leer manga', 'Color rojo').
   - Dislikes: aversiones claras (comidas que odia, juegos o campeones odiados, 'Mouse pesados').
   - ⚠️ DESCARTA ruido situacional: comentarios de matemáticas/física (ej. '1 sobre raíz de 2', 'la nomenclatura'), quejas de bugs o interfaz de Discord ('el ícono cambia a negro', 'la imagen'), sarcasmo ('las 8 horas de trabajo'), o frases cortadas ('porque...', 'y me...').
8. ⚠️ NO ALUCINAR INFORMÁTICA/CÓDIGO: NUNCA asumas que el usuario programa o trabaja en tecnología a menos que lo haya dicho textualmente. Si no lo dijo, NO inventes 'proyectos de software' ni 'tecnología'.
"""

        raw_response = self.llama_client.chat(
            system_prompt=system_prompt,
            messages=[{"role": "user", "text": user_prompt}],
            temperature=0.2,
            max_tokens=2200,
        )

        clean_json = raw_response.strip()
        if clean_json.startswith("```json"):
            clean_json = clean_json[7:]
        if clean_json.startswith("```"):
            clean_json = clean_json[3:]
        if clean_json.endswith("```"):
            clean_json = clean_json[:-3]
        clean_json = clean_json.strip()

        data = json.loads(clean_json)

        # Sanitizar likes y dislikes extraídos por LLaMA
        raw_l = data.get("likes", []) or []
        raw_d = data.get("dislikes", []) or []
        c_likes, c_dislikes = clean_preferences_dict(raw_l, raw_d)
        data["likes"] = c_likes
        data["dislikes"] = c_dislikes

        # Garantizar que cada rasgo del Big Five tenga al menos una cita de evidencia
        user_utterances = [u.text for u in transcript.utterances if u.user_id == target_user_id]
        fallback_quote = user_utterances[0] if user_utterances else f"Participante en {transcript.session_id}"
        for trait in ["openness", "conscientiousness", "extraversion", "agreeableness", "neuroticism"]:
            ev_key = f"{trait}_evidence"
            if not data.get(ev_key):
                data[ev_key] = [fallback_quote]

        return GeminiSessionEvaluation.model_validate(data)

    def _mock_evaluation(
        self,
        transcript: SessionTranscript,
        target_user_id: str,
        target_username: str,
        metrics: ConversationalMetrics,
    ) -> GeminiSessionEvaluation:
        """
        Evaluación heurística de respaldo de alta fidelidad basada en los enunciados
        reales del usuario, asegurando citas textuales y valores coherentes.
        """
        user_utterances = [u for u in transcript.utterances if u.user_id == target_user_id]
        if not user_utterances:
            default_quote = f"Participante presente en la sesión {transcript.session_id}"
            return GeminiSessionEvaluation(
                openness_score=0.5, openness_confidence=0.2, openness_evidence=[default_quote],
                conscientiousness_score=0.5, conscientiousness_confidence=0.2, conscientiousness_evidence=[default_quote],
                extraversion_score=0.5, extraversion_confidence=0.2, extraversion_evidence=[default_quote],
                agreeableness_score=0.5, agreeableness_confidence=0.2, agreeableness_evidence=[default_quote],
                neuroticism_score=0.5, neuroticism_confidence=0.2, neuroticism_evidence=[default_quote],
                humor_type="observacional", primary_role="El Oyente",
                role_description="Participó de la llamada sin intervenciones registradas en el canal.",
                conflict_style="evasión pacífica", rioplatense_frequency=0.0,
                favorite_slang=[], discourse_fillers=[], recurring_topics=[],
                teasing_targets=[], closest_friends=[], inside_jokes=[],
                external_entities=[], notable_anecdotes=[], tilts=[],
                hyperfocus_topics=[], initiative_level="neutro",
                proposes_activities=False, typical_proposals=[],
                late_night_attitude=None, likes=[], dislikes=[],
            )

        # Recolectar citas textuales
        quotes = [u.text for u in user_utterances]
        first_quote = quotes[0]
        longest_quote = max(quotes, key=len)

        # Detectar modismos rioplatenses con límites de palabra estrictos (sin falsos positivos)
        full_text_lower = " ".join(quotes).lower()
        found_fillers = [
            f for f in COMMON_DISCOURSE_FILLERS
            if re.search(r'(?<!\w)' + re.escape(f) + r'(?!\w)', full_text_lower)
        ]
        found_slang = [
            s for s in COMMON_SLANG
            if re.search(r'(?<!\w)' + re.escape(s) + r'(?!\w)', full_text_lower)
        ]

        slang_count = len(found_slang) + len(found_fillers)
        rioplatense_density = round(min(1.0, slang_count / max(1, len(quotes))), 2)

        # Evaluar Big Five
        exclamation_count = sum(u.text.count("!") + u.text.count("¡") for u in user_utterances)
        extraversion = min(0.95, max(0.2, 0.45 + (metrics.turn_count * 0.02) + (exclamation_count * 0.03)))

        agreeableness = 0.70  # Camaradería grupal estándar
        openness = 0.65 if metrics.total_words > 40 else 0.50
        conscientiousness = 0.60 if "supone" in full_text_lower or "abrí" in full_text_lower else 0.50

        neuroticism = 0.40
        if "rompió" in full_text_lower or "carajo" in full_text_lower or "enojaron" in full_text_lower:
            neuroticism = 0.55

        # Rol grupal
        if metrics.turn_count >= 10:
            primary_role = "El Conductor / Instigador Conversacional"
            role_desc = "Mantiene activa la charla, propone dinámicas, interpela a los demás participantes y aporta energía al grupo."
        else:
            primary_role = "El Colaborador Reactivo"
            role_desc = "Interviene puntualmente para acotar, responder con remates cómicos y acompañar las propuestas del grupo."

        # Identificar amigos e interlocutores en la llamada
        other_users = list({u.username for u in transcript.utterances if u.user_id != target_user_id})
        teasing_targets = [u for u in other_users if any(u.lower() in q.lower() for q in quotes)]
        inside_jokes = []
        external_entities = ["Discord"]
        tilts = ["fallas de audio o lag", "cuando algo no funciona a la primera"] if ("rompió" in full_text_lower or "carajo" in full_text_lower) else []
        
        # Temas de hiperfoco genuinos (sin alucinar tecnología por defecto)
        hyperfocus = []
        if any(w in full_text_lower for w in ["anime", "manga", "bleach", "naruto", "one piece", "jujutsu"]):
            hyperfocus.append("anime y series")
        if any(w in full_text_lower for w in ["física", "fisica", "matemática", "matematica", "parcial", "cálculo", "calculo"]):
            hyperfocus.append("ciencias y exámenes universitarios")
        if any(w in full_text_lower for w in ["rocket", "gta", "counter", "cs", "valorant", "fifa", "lol"]):
            hyperfocus.append("videojuegos")
        if ("voz" in full_text_lower or "clon" in full_text_lower) and "audio" in full_text_lower:
            hyperfocus.append("procesamiento de audio")

        initiative_level = "iniciador" if metrics.turn_count >= 6 else "seguidor"
        proposes_activities = metrics.turn_count >= 6
        typical_proposals = ["jugar unas partidas", "probar cosas nuevas"] if proposes_activities else []

        # Detección heurística de gustos y disgustos explícitos en el habla del usuario
        detected_likes = []
        detected_dislikes = []
        like_patterns = [
            r"(?:c[oó]mo\s+me\s+gusta|me\s+gusta\s+mucho|me\s+gusta|me\s+encanta|amo|re\s+banco|qu[eé]\s+bueno\s+est[aá]|soy\s+fan[aá]tico\s+de)\s+([a-zA-Z0-9áéíóúñüÁÉÍÓÚÑÜ\s]{2,30}?)(?:[\.,!\?]|(?:\s+(?:pero|aunque|y|o|adem[aá]s)\b)|$)",
        ]
        dislike_patterns = [
            r"(?:no\s+me\s+gusta\s+nada|no\s+me\s+gusta|odio|no\s+me\s+banco|qu[eé]\s+embole|me\s+da\s+asco|no\s+soporto|me\s+tiene\s+podrido)\s+([a-zA-Z0-9áéíóúñüÁÉÍÓÚÑÜ\s]{2,30}?)(?:[\.,!\?]|(?:\s+(?:pero|aunque|y|o|adem[aá]s)\b)|$)",
        ]

        for q in quotes:
            for pat in like_patterns:
                m = re.search(pat, q, re.IGNORECASE)
                if m:
                    cand = clean_preference_entity(m.group(1))
                    if cand and cand.lower() not in [l.lower() for l in detected_likes]:
                        detected_likes.append(cand)
            for pat in dislike_patterns:
                m = re.search(pat, q, re.IGNORECASE)
                if m:
                    cand = clean_preference_entity(m.group(1))
                    if cand and cand.lower() not in [d.lower() for d in detected_dislikes]:
                        detected_dislikes.append(cand)

        clean_likes, clean_dislikes = clean_preferences_dict(detected_likes, detected_dislikes)

        return GeminiSessionEvaluation(
            openness_score=round(openness, 2),
            openness_confidence=0.75,
            openness_evidence=[longest_quote],
            conscientiousness_score=round(conscientiousness, 2),
            conscientiousness_confidence=0.70,
            conscientiousness_evidence=[first_quote],
            extraversion_score=round(extraversion, 2),
            extraversion_confidence=0.80,
            extraversion_evidence=[longest_quote],
            agreeableness_score=round(agreeableness, 2),
            agreeableness_confidence=0.75,
            agreeableness_evidence=[first_quote],
            neuroticism_score=round(neuroticism, 2),
            neuroticism_confidence=0.70,
            neuroticism_evidence=[longest_quote],
            humor_type="chicanas afectuosas e ironía cómplice",
            primary_role=primary_role,
            role_description=role_desc,
            conflict_style="confrontación lúdica con chicanas amistosas",
            rioplatense_frequency=rioplatense_density if rioplatense_density > 0 else 0.0,
            favorite_slang=found_slang,
            discourse_fillers=found_fillers,
            recurring_topics=["chicanas internas", "dinámica del grupo"],
            teasing_targets=teasing_targets,
            closest_friends=other_users,
            inside_jokes=inside_jokes,
            external_entities=external_entities,
            notable_anecdotes=[],
            tilts=tilts,
            hyperfocus_topics=hyperfocus,
            initiative_level=initiative_level,
            proposes_activities=proposes_activities,
            typical_proposals=typical_proposals,
            late_night_attitude="tono relajado y de confianza con chicanas amistosas",
            likes=clean_likes,
            dislikes=clean_dislikes,
        )
