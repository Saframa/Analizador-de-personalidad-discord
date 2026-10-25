"""
Cliente de Respaldo para Modelos LLaMA (LlamaClient).
Proporciona inferencia gratuita cuando la cuota de Gemini API se agota o falla.
Soporta:
1. Groq Cloud (API oficial ultrarrápida gratuita para LLaMA 3.3 70B / 3.1 8B).
2. OpenRouter Free (meta-llama/llama-3.3-70b-instruct:free).
3. Servidor Local Ollama (http://localhost:11434/v1).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Dict, List, Optional
import requests
from dotenv import load_dotenv

# Cargar automáticamente .env si no fue cargado previamente
load_dotenv()
load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")

logger = logging.getLogger(__name__)

DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
DEFAULT_OPENROUTER_MODEL = "meta-llama/llama-3.3-70b-instruct:free"
DEFAULT_OLLAMA_MODEL = "llama3.1"


class LlamaClient:
    """Cliente unificado para invocar modelos LLaMA cuando Gemini agota su cuota."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        provider: Optional[str] = None,
    ):
        # 1. Groq API Key (GROQ_API_KEY o LLAMA_API_KEY)
        if api_key is not None:
            self.groq_key = api_key.strip()
        else:
            self.groq_key = (
                os.getenv("GROQ_API_KEY")
                or os.getenv("LLAMA_API_KEY")
                or ""
            ).strip()

        # 2. OpenRouter API Key
        self.openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip()

        # 3. Ollama Host
        self.ollama_host = (os.getenv("OLLAMA_HOST") or "http://localhost:11434").rstrip("/")

        self.custom_model = model
        # Proveedor y modelo que respondieron la última vez (para mostrar en la GUI/CLI)
        self.last_provider: Optional[str] = None
        self.last_model: Optional[str] = None
        self.provider = provider  # "groq", "openrouter", "ollama", o auto

        self._groq_client = None
        if self.groq_key and (not self.provider or self.provider == "groq"):
            try:
                from groq import Groq

                self._groq_client = Groq(api_key=self.groq_key, max_retries=0, timeout=12.0)
            except Exception as e:
                logger.warning(f"No se pudo inicializar cliente Groq: {e}")

    def is_available(self) -> bool:
        """Determina si existe al menos un proveedor de LLaMA configurado y listo."""
        if bool(self.groq_key):
            return True
        if bool(self.openrouter_key):
            return True
        return self._check_ollama_alive()

    def _check_ollama_alive(self) -> bool:
        """Verifica rápidamente si hay una instancia de Ollama activa en local."""
        try:
            r = requests.get(f"{self.ollama_host}/api/version", timeout=0.8)
            return r.status_code == 200
        except Exception:
            return False

    def chat(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 400,
    ) -> str:
        """
        Envía la conversación a LLaMA y retorna la respuesta en personaje.
        messages debe ser una lista de dicts con 'role' ('user' o 'assistant') y 'text' (o 'content').
        """
        formatted_messages = [{"role": "system", "content": system_prompt}]
        for m in messages:
            role = m.get("role", "user")
            content = m.get("text") or m.get("content") or ""
            if content.strip():
                formatted_messages.append({"role": role, "content": content})

        # Intento 1: Groq Cloud (Ultra rápido y gratuito)
        if self.groq_key:
            try:
                return self._call_groq(formatted_messages, temperature, max_tokens)
            except Exception as e:
                logger.warning(f"Fallo en Groq LLaMA: {e}. Probando proveedores alternativos...")

        # Intento 2: OpenRouter Free
        if self.openrouter_key:
            try:
                return self._call_openrouter(formatted_messages, temperature, max_tokens)
            except Exception as e:
                logger.warning(f"Fallo en OpenRouter LLaMA: {e}")

        # Intento 3: Ollama Local
        if self._check_ollama_alive():
            try:
                return self._call_ollama(formatted_messages, temperature, max_tokens)
            except Exception as e:
                logger.warning(f"Fallo en Ollama local: {e}")

        raise RuntimeError(
            "No hay ningún proveedor de LLaMA disponible o configurado. "
            "Para activar LLaMA gratuito, agrega GROQ_API_KEY a tu archivo .env "
            "(consíguela en 1 minuto en https://console.groq.com/keys)."
        )

    def _resolve_groq_model(self, client, requested_model: Optional[str] = None) -> str:
        """Determina de forma dinámica el mejor modelo disponible en Groq."""
        if hasattr(self, "_cached_groq_model") and self._cached_groq_model:
            return self._cached_groq_model

        target = requested_model or self.custom_model or os.getenv("LLAMA_MODEL")
        try:
            available_models = [m.id for m in client.models.list().data]
            if target and target in available_models:
                self._cached_groq_model = target
                return target

            candidates = [
                "llama-3.3-70b-versatile",
                "llama-3.1-8b-instant",
                "openai/gpt-oss-120b",
                "openai/gpt-oss-20b",
                "qwen/qwen3.8-27b",
                "allam-2-7b",
            ]
            for cand in candidates:
                if cand in available_models:
                    logger.info(f"Modelo Groq seleccionado: {cand}")
                    self._cached_groq_model = cand
                    return cand

            chat_models = [
                m for m in available_models
                if "whisper" not in m and "guard" not in m
            ]
            if chat_models:
                self._cached_groq_model = chat_models[0]
                return chat_models[0]
        except Exception as e:
            logger.warning(f"No se pudo consultar lista de modelos Groq: {e}")

        return target or DEFAULT_GROQ_MODEL

    def _call_groq(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Ejecuta inferencia con la API oficial de Groq con fallback automático entre modelos."""
        from groq import Groq

        client = self._groq_client or Groq(api_key=self.groq_key, max_retries=1, timeout=12.0)
        primary_model = self._resolve_groq_model(client)
        models_to_try = [primary_model]
        for fallback_m in ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"]:
            if fallback_m not in models_to_try:
                models_to_try.append(fallback_m)

        last_error = None
        for m_name in models_to_try:
            try:
                completion = client.chat.completions.create(
                    model=m_name,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max(max_tokens, 350),
                )
                content = (completion.choices[0].message.content or "").strip()
                if content:
                    self.last_provider, self.last_model = "Groq", m_name
                    return content
            except Exception as e:
                last_error = e
                logger.warning(f"Groq modelo '{m_name}' falló ({e}). Probando alternativa...")
                continue

        if last_error:
            raise last_error
        return ""

    def _call_openrouter(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Ejecuta inferencia a través de OpenRouter Free API."""
        model_name = self.custom_model or os.getenv("LLAMA_MODEL") or DEFAULT_OPENROUTER_MODEL
        headers = {
            "Authorization": f"Bearer {self.openrouter_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/Saframa/Analizador-de-personalidad-discord",
            "X-Title": "Discord AI Digital Twin",
        }
        payload = {
            "model": model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        res = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            json=payload,
            headers=headers,
            timeout=25,
        )
        res.raise_for_status()
        data = res.json()
        self.last_provider, self.last_model = "OpenRouter", model_name
        return data["choices"][0]["message"]["content"].strip()

    def _call_ollama(
        self,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Ejecuta inferencia en una instancia local de Ollama."""
        model_name = self.custom_model or os.getenv("LLAMA_MODEL") or DEFAULT_OLLAMA_MODEL
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
            },
        }
        res = requests.post(
            f"{self.ollama_host}/api/chat",
            json=payload,
            timeout=30,
        )
        res.raise_for_status()
        data = res.json()
        self.last_provider, self.last_model = "Ollama", model_name
        return data.get("message", {}).get("content", "").strip()
