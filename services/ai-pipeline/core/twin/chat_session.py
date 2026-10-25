"""
Sesión Conversacional Interactiva del Gemelo Digital (Digital Twin Chat Session).
Mantiene el contexto, procesa réplicas en tiempo real con Gemini API
y reproduce fielmente la personalidad, rol y dialecto del usuario perfilado.
"""

from __future__ import annotations

import os
import random
import re
import time
from typing import Dict, Iterable, List, Optional

from core.contracts.models import UserProfile
from core.twin.compiler import (
    build_name_lookup,
    calculate_twin_temperature,
    compile_twin_prompt,
    display_label,
)
from core.twin.corpus import (
    filter_quotes,
    load_dialogue_pairs,
    retrieve_relevant_pairs,
    select_representative_pairs,
)
from core.twin.llama_client import LlamaClient


# Circuit Breaker global para cuota y estado de salud de Gemini
_GEMINI_COOLDOWN_UNTIL: float = 0.0

# Mensajes del historial que se envían al modelo (los más recientes)
MAX_HISTORY_MESSAGES = 24

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U0000FE0F\U0000200D]+"
)


def is_gemini_in_cooldown() -> bool:
    global _GEMINI_COOLDOWN_UNTIL
    return time.time() < _GEMINI_COOLDOWN_UNTIL


def mark_gemini_cooldown(seconds: float = 300.0) -> None:
    global _GEMINI_COOLDOWN_UNTIL
    _GEMINI_COOLDOWN_UNTIL = time.time() + seconds


def safe_print(msg: str) -> None:
    try:
        print(msg)
    except Exception:
        try:
            print(msg.encode("ascii", errors="replace").decode("ascii"))
        except Exception:
            pass


def clean_reply(text: str, speaker_names: Iterable[str] = ()) -> str:
    """
    Deja solo el mensaje del gemelo: quita prefijos "Nombre:", comillas envolventes,
    acciones entre asteriscos, emojis y turnos extra que el modelo inventa para otros.
    """
    original = (text or "").strip()
    names = sorted({n for n in speaker_names if n} | {"Vos", "Tú", "Tu", "Yo"}, key=len, reverse=True)
    prefix_re = re.compile(r"^\s*(?:" + "|".join(re.escape(n) for n in names) + r")\s*(?:\([^)]*\))?\s*:\s*", re.IGNORECASE)

    cleaned = prefix_re.sub("", original)
    # Si el modelo siguió escribiendo el diálogo ("Amigo: ..."), cortar ahí
    cleaned = re.split(r"\n+\s*[\w áéíóúñ.]{1,30}:\s", cleaned)[0]
    cleaned = cleaned.strip()
    if len(cleaned) >= 2 and cleaned[0] in "\"“«'" and cleaned[-1] in "\"”»'":
        cleaned = cleaned[1:-1].strip()
    cleaned = re.sub(r"\*[^*\n]{1,80}\*", "", cleaned)
    cleaned = _EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned).strip()
    return cleaned or original


class DigitalTwinChat:
    def __init__(
        self,
        profile: UserProfile,
        system_prompt: Optional[str] = None,
        few_shot_dialogues: Optional[List[Dict[str, str]]] = None,
        verbatim_quotes: Optional[List[str]] = None,
        base_storage_dir: Optional[str] = None,
        model_name: Optional[str] = None,
        api_key: Optional[str] = None,
        mock: bool = False,
        backend: str = "auto",
        llama_client: Optional[LlamaClient] = None,
        interlocutor: Optional[UserProfile] = None,
        name_lookup: Optional[Dict[str, str]] = None,
    ):
        self.profile = profile
        self.base_storage_dir = base_storage_dir
        self.interlocutor = interlocutor

        # Corpus completo de intercambios reales: base para ejemplos fijos y recuperación por turno
        self.dialogue_pairs: List[Dict] = (
            load_dialogue_pairs(base_storage_dir, profile.user_id) if base_storage_dir else []
        )
        if few_shot_dialogues is None and self.dialogue_pairs:
            few_shot_dialogues = select_representative_pairs(self.dialogue_pairs, 4)
        if verbatim_quotes is None and self.dialogue_pairs:
            ranked = sorted(self.dialogue_pairs, key=lambda p: p["score"], reverse=True)
            verbatim_quotes = filter_quotes((p["reply"] for p in ranked), 4)

        if name_lookup is None and base_storage_dir:
            name_lookup = self._load_name_lookup(base_storage_dir)
        self.name_lookup = name_lookup or {}

        self.few_shot_dialogues = few_shot_dialogues
        self.verbatim_quotes = verbatim_quotes
        self._fixed_system_prompt = system_prompt
        self.system_prompt = system_prompt or self._compile_prompt(relevant=None)
        self.temperature = calculate_twin_temperature(profile)
        self.model_name = model_name or os.getenv("GEMINI_MODEL", "gemini-flash-latest")
        self.api_key = api_key or os.getenv("GEMINI_API_KEY")
        self.backend = backend  # "auto", "gemini", o "llama"
        self.backend_used = backend
        self.llama_client = llama_client or LlamaClient()
        self.mock = mock or (not self.api_key or self.api_key == "tu_api_key_aqui")

        self.history: List[Dict[str, str]] = []
        self._client = None

        # Si el modelo pedido es explícitamente LLaMA o backend='llama', forzar LLaMA
        if self.backend == "llama" or "llama" in self.model_name.lower():
            self.backend = "llama"
        elif not self.mock and self.backend in ("auto", "gemini") and not is_gemini_in_cooldown():
            self._init_client()

    @staticmethod
    def _load_name_lookup(base_storage_dir: str) -> Dict[str, str]:
        try:
            from core.user_manager.manager import UserManager

            return build_name_lookup(UserManager(base_storage_dir).list_users())
        except Exception:
            return {}

    def _compile_prompt(self, relevant: Optional[List[Dict]]) -> str:
        return compile_twin_prompt(
            self.profile,
            few_shot_dialogues=self.few_shot_dialogues,
            verbatim_quotes=self.verbatim_quotes,
            relevant_dialogues=relevant,
            interlocutor=self.interlocutor,
            name_lookup=self.name_lookup,
        )

    def build_turn_prompt(self) -> str:
        """System prompt del turno actual: el base más los momentos reales parecidos a lo que se habla."""
        if self._fixed_system_prompt:
            return self._fixed_system_prompt
        recent_user = [m["text"] for m in self.history if m["role"] == "user"][-2:]
        relevant = retrieve_relevant_pairs(
            self.dialogue_pairs,
            " ".join(recent_user),
            k=4,
            exclude=self.few_shot_dialogues,
        )
        return self._compile_prompt(relevant) if relevant else self.system_prompt

    def _init_client(self) -> None:
        try:
            from google import genai
            from google.genai import types

            # Timeout de 10 segundos (mínimo permitido por Google GenAI) para evitar bloqueos
            http_opts = types.HttpOptions(timeout=10000)
            self._client = genai.Client(api_key=self.api_key, http_options=http_opts)
        except Exception as e:
            safe_print(f"⚠️  Aviso: No se pudo conectar a Gemini API ({e}). Activando fallback a LLaMA.")
            self.mock = True

    def _recent_history(self) -> List[Dict[str, str]]:
        recent = self.history[-MAX_HISTORY_MESSAGES:]
        while recent and recent[0]["role"] != "user":
            recent = recent[1:]
        return recent

    def _gemini_generate(self, system_prompt: str) -> str:
        from google.genai import types

        contents = [
            types.Content(
                role="user" if m["role"] == "user" else "model",
                parts=[types.Part(text=m["text"])],
            )
            for m in self._recent_history()
        ]
        config_kwargs = {"system_instruction": system_prompt, "temperature": self.temperature}
        # En un chat casual el razonamiento interno solo agrega latencia (2.5 Pro no permite apagarlo)
        model_lower = self.model_name.lower()
        if "2.5" in model_lower and "pro" not in model_lower:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        response = self._client.models.generate_content(
            model=self.model_name,
            contents=contents,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        return response.text.strip() if response and response.text else ""

    def _llama_label(self) -> str:
        provider = getattr(self.llama_client, "last_provider", None)
        model = getattr(self.llama_client, "last_model", None)
        if isinstance(provider, str) and provider:
            return f"{provider} · {model}" if isinstance(model, str) and model else provider
        return "LLaMA"

    def _speaker_names(self) -> List[str]:
        names = [self.profile.username, display_label(self.profile), *self.profile.nicknames]
        if self.interlocutor:
            names += [self.interlocutor.username, display_label(self.interlocutor)]
        return names

    def _accept(self, raw_reply: str, backend_label: str) -> str:
        reply = clean_reply(raw_reply, self._speaker_names())
        self.history.append({"role": "assistant", "text": reply})
        self.backend_used = backend_label
        return reply

    def _try_llama(self, system_prompt: str) -> Optional[str]:
        reply = self.llama_client.chat(
            system_prompt=system_prompt,
            messages=self._recent_history(),
            temperature=self.temperature,
        )
        return self._accept(reply, self._llama_label()) if reply else None

    def send_message(self, user_message: str, max_retries: int = 1) -> str:
        """
        Envía un mensaje al Gemelo Digital y retorna su respuesta en personaje.
        Garantiza respuestas en <1s mediante circuito rápido a LLaMA si Gemini está agotado o lento.
        """
        clean_input = user_message.strip()
        if not clean_input:
            return ""

        self.history.append({"role": "user", "text": clean_input})
        turn_prompt = self.build_turn_prompt()

        # 1. Si el backend es explícitamente LLaMA o Gemini está en cooldown por cuota
        use_llama = self.backend == "llama" or (self.backend == "auto" and is_gemini_in_cooldown())
        if use_llama and self.llama_client and self.llama_client.is_available():
            try:
                reply = self._try_llama(turn_prompt)
                if reply:
                    return reply
            except Exception as e:
                safe_print(f"⚠️  [Error en LLaMA API: {e}]")

        # 2. Si no es mock, backend es auto/gemini, y Gemini NO está en cooldown
        last_error = None
        if not self.mock and self._client and not is_gemini_in_cooldown():
            try:
                reply = self._gemini_generate(turn_prompt)
                if reply:
                    return self._accept(reply, f"Gemini · {self.model_name}")
            except Exception as e:
                last_error = e
                # Ante cualquier error en Gemini (429 cuota, 503 saturación, 400, etc.), activar cooldown y migrar a LLaMA
                mark_gemini_cooldown(600.0)
                if self.backend == "auto":
                    self.backend = "llama"
                safe_print(f"⚠️  [Gemini no disponible ({e}). Activando LLaMA...]")

        # 3. Fallback a LLaMA ante fallo de Gemini
        if self.llama_client and self.llama_client.is_available():
            try:
                safe_print("🦙 [Delegando respuesta a LLaMA]...")
                reply = self._try_llama(turn_prompt)
                if reply:
                    return reply
            except Exception as llama_err:
                safe_print(f"⚠️  [Error en fallback LLaMA: {llama_err}]")

        # 4. Último recurso: modo offline preprogramado
        if last_error:
            safe_print(f"⚠️  [Modo contingencia: usando réplica heurística offline]")
        elif self.mock:
            safe_print("⚠️  [Modo Mock: Sin API Key de Gemini ni LLaMA configurada. Usando réplica estática.]")

        fallback = self._mock_response(clean_input)
        self.history.append({"role": "assistant", "text": fallback})
        self.backend_used = "Modo Offline"
        return fallback

    def _mock_response(self, user_message: str) -> str:
        """
        Generador heurístico de réplicas en personaje para pruebas offline.
        """
        slang = self.profile.dialect_markers.favorite_slang or ["bien", "tranqui"]
        fillers = self.profile.dialect_markers.discourse_fillers or ["che", "bueno"]

        chosen_slang = random.choice(slang)
        chosen_filler = random.choice(fillers)

        templates = [
            f"¡Qué hacés {chosen_filler}! Sí, totalmente, está {chosen_slang} lo que decís.",
            f"Pará un cacho {chosen_filler}... ¿en serio me estás diciendo eso? Ni ahí.",
            f"Jajaja sos un perro {chosen_filler}, dejá quieto que esto está {chosen_slang}.",
            f"Ta, mirá, como siempre te digo: está todo {chosen_slang}, tranqui.",
            f"¡Of! Te juro que se me rompió todo recién. Pero bueno {chosen_filler}, andamos en esa.",
        ]

        if "cómo estás" in user_message.lower() or "como andas" in user_message.lower():
            return f"¡Buenas {chosen_filler}! Acá andamos, tirando para no aflojar. ¿Vos qué onda?"

        return random.choice(templates)

    def reset(self) -> None:
        """Reinicia el historial de la conversación."""
        self.history.clear()
