# Discord AI Profiler & Digital Twin 🧠🎙️

[![CI](https://github.com/Saframa/Analizador-de-personalidad-discord/actions/workflows/ci.yml/badge.svg)](https://github.com/Saframa/Analizador-de-personalidad-discord/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.13-blue)](https://www.python.org/)
[![Node.js](https://img.shields.io/badge/node-%3E%3D18.0.0-green)](https://nodejs.org/)
[![Hardware](https://img.shields.io/badge/hardware-NVIDIA%20RTX%204070%20(12GB)-76B900)](https://www.nvidia.com/)
[![License](https://img.shields.io/badge/license-MIT-informational)](LICENSE)

Sistema autónomo de captura de audio en Discord, perfilado psicológico/conductual con IA y creación de gemelos digitales conversacionales (Chatbot réplica + Clonación de voz neuronal local) optimizado para **NVIDIA GeForce RTX 4070 (12 GB VRAM)** y calibrado específicamente para el sociolecto uruguayo y rioplatense.

---

## 🏗️ Arquitectura Desacoplada Monorepo

El sistema está diseñado bajo el principio de **desacoplamiento estricto** (*Contract-First Architecture*): la captura de audio en tiempo real y el procesamiento intensivo con IA son subsistemas independientes que se comunican exclusivamente a través de contratos de datos formales JSON Schema Draft-07 en [`docs/specs/`](docs/specs/).

```mermaid
flowchart TD
    subgraph DiscordNetwork ["Entorno Externo: Discord"]
        GW["Discord Voice Gateway\n(WebSockets / UDP Opus)"]
    end

    subgraph ServiceRecorder ["Componente 1: Voice Recorder Service (Node.js / TypeScript)"]
        Watcher["Presence & Channel Watcher\n(Regla: >= 2 usuarios)"]
        Demux["Audio Stream Demuxer\n(@discordjs/voice + SSRC)"]
        OggWriter["Ogg Opus Writer\n(0% CPU, 90% Ahorro Disco)"]
        Rolling["Rolling Sessions Timer\n(Segmentación cada 15 min)"]
        
        Watcher --> Demux
        Demux --> OggWriter
        Demux --> Rolling
    end

    subgraph StorageLayer ["Capa de Persistencia & Contratos (storage/)"]
        RawSessions["storage/raw_sessions/<SESSION_ID>/\n• audio/<USER_ID>.ogg\n• session_metadata.json\n• transcript.json"]
        CleanSamples["storage/clean_samples/<USER_ID>/\n• sample_clean_60s.wav (24kHz Mono -18 LUFS)"]
        Profiles["storage/profiles/<USER_ID>/\n• profile.json (Big Five, Vínculos, Lore, Triggers)"]
        Backups["storage/backups/\n• profiles_backup_YYYY-MM-DD.zip"]
    end

    subgraph ServiceAI ["Componente 2: AI Processing Pipeline (Python / CUDA - RTX 4070)"]
        WatchDaemon["Daemon Autónomo (watch)\n(Win32 Anti-Sleep + Cuarentena)"]
        STT["faster-whisper (CUDA FP16)\n(Transcripción con hotwords locales)"]
        VAD["Silero VAD v5\n(Solapamientos y silencios)"]
        Curator["Voice Curator\n(Extracción de 60s normalizados)"]
        Threader["Discourse Graph Threader\n(Reconstrucción de hilos: 0 tokens)"]
        Profiler["Psychological Profiler\n(Gemini API + Protocolo Anti-Alucinaciones)"]
        Synthesizer["Longitudinal Synthesizer\n(Promedio adaptativo N -> N+1)"]
        Purger["Audio Purger\n(100% Ahorro de Disco tras el análisis)"]

        WatchDaemon --> STT
        STT --> VAD
        VAD --> Curator
        STT --> Threader
        Threader --> Profiler
        Profiler --> Synthesizer
        Synthesizer --> Purger
    end

    subgraph ServiceTwin ["Componente 3: Digital Twin Engine (Python / CUDA)"]
        PromptCompiler["Jinja2 System Prompt Compiler\n(Inyección de personalidad, lore, few-shot)"]
        ChatReplica["Interactive Chat Replica\n(Gemini API + fallback LLaMA: Groq / OpenRouter / Ollama)"]
        TTSClone["Local Voice Cloning Engine\n(VoiceStudio local o F5-TTS en RTX 4070)"]

        PromptCompiler --> ChatReplica
        ChatReplica --> TTSClone
    end

    %% Relaciones de flujo
    GW <-->|"RTP Opus Streams"| Demux
    OggWriter -->|"Escribe audio Ogg"| RawSessions
    Rolling -->|"Genera session_metadata.json"| RawSessions

    RawSessions -.->|"Lectura periódica"| WatchDaemon
    Curator -->|"Persiste muestra curada"| CleanSamples
    Synthesizer -->|"Actualiza perfiles"| Profiles
    Synthesizer -->|"Genera snapshots diarios"| Backups

    Profiles -.->|"Carga perfil acumulado"| PromptCompiler
    CleanSamples -.->|"Carga audio de acondicionamiento"| TTSClone
```

### Componente 4: Dashboard de Escritorio y API

* **API REST local (`services/ai-pipeline/api/server.py`, FastAPI en `127.0.0.1:8000`):** expone estado de los daemons, control del grabador y del vigilante, canales de Discord, logs del pipeline, estadísticas globales, grafo social, usuarios y avatares, chat con el gemelo y TTS.
* **App de escritorio (`services/desktop-gui`, Electron + React + Vite + Tailwind):** levanta el backend de Python automáticamente y ofrece las vistas *Estadísticas Globales*, *Amigos y Perfiles*, *Dinámica Social*, *Canales de Voz*, *Hardware y Vigilante* y *Estudio de Voz TTS*, además del chat con cada gemelo.
* **Base de datos SQLite (`storage/profiler.db`, modo WAL):** centraliza usuarios, evolución del Big Five, vocabulario, gustos/disgustos, sesiones e historial de chat. Se sincroniza con los `profile.json` (`core/db/sync.py`), que siguen siendo la fuente de los contratos.

---

## ⚡ Capacidades Principales

1. **Grabación Continua en Intervalos de 15 Minutos (*Rolling Sessions*):**
   * El bot rota sesiones automáticamente cada 15 minutos sin abandonar el canal de voz.
   * Si una llamada dura 8 horas, genera 32 bloques independientes. Si ocurre un corte de luz en la hora 7:50, solo se pierden los últimos minutos y el resto queda procesado y a salvo.
2. **Monitoreo Longitudinal Multidimensional (> 1 Mes de Llamadas):**
   * **Big Five (OCEAN):** Apertura, Responsabilidad, Extraversión, Amabilidad, Neuroticismo con citas textuales obligatorias (protocolo anti-alucinaciones).
   * **Matriz de Afinidad y Grafo Social (`SocialDynamics`):** A quién responde más, amigos más cercanos y a quién le dirige chicanas/bromas.
   * **Lore Grupal y Memoria Episódica (`GroupLore`):** *Inside jokes*, frases meme, entidades externas (juegos, proyectos) y anécdotas compartidas.
   * **Disparadores Emocionales (`EmotionalTriggers`):** *Tilts* (frustraciones/quejas) vs *Hiperfocos* (temas donde habla con pasión).
   * **Iniciativa y Rol Operativo (`ActivityInitiative`):** Si es iniciador o seguidor de planes, y qué juegos suele proponer.
   * **Cronotipo (`TemporalPatterns`):** Distribución horaria (noctámbulo, vespertino, madrugador) y variaciones de tono en la madrugada.
3. **Comprensión de Contexto Conversacional Zero-Tokens (`DiscourseThreader`):**
   * Conecta qué amigo le responde a quién y reconstruye árboles de respuesta jerárquicos utilizando grafos de discurso y similitud léxica sin consumir tokens de Gemini.
4. **Gemelo Digital Interactivo con Clonación de Voz Local (TTS):**
   * Chat en tiempo real que adopta el rol, humor, jerga uruguaya y cadencia exacta del amigo.
   * Síntesis de voz condicionada con la muestra limpia de 60 segundos del usuario. Motor configurable con `TTS_ENGINE`: **VoiceStudio** local (OmniVoice / CosyVoice en `localhost:3900`), **F5-TTS** en la RTX 4070, o `mock` sin GPU; en modo `auto` usa VoiceStudio si está activo.
   * Si la cuota de Gemini se agota o falla, el chat y el perfilado conmutan a **LLaMA 3.3** vía Groq, OpenRouter (gratis) u Ollama local.
   * **Gustos y aversiones (`preference_cleaner`):** las preferencias extraídas se normalizan y filtran para registrar solo entidades legítimas (juegos, comidas, aficiones), descartando fragmentos de frases y sarcasmo.
5. **Resiliencia Industrial y Operación Desatendida:**
   * **Win32 Anti-Sleep API:** Evita la suspensión de Windows durante el procesamiento nocturno.
   * **Cola de Cuarentena (`.failed`):** Archivos corruptos se aíslan sin detener el bucle.
   * **Purga Automática de Disco:** Elimina los audios pesados tras el análisis, conservando la transcripción y las muestras de 60s (~2.8 MB por amigo de por vida).
   * **Backups Diarios:** Snapshots `.zip` automáticos con retención de 30 días.
   * **Logging Rotativo:** Historial persistente en `storage/logs/pipeline.log` (10 MB x 5 copias).

---

## 📋 Requisitos Previos

* **Sistema Operativo:** Windows 10/11 (probado nativamente) o Linux.
* **GPU:** NVIDIA GeForce RTX 3060 / 4060 / 4070 / 4080 / 4090 con soporte CUDA 12 y $\ge 8$ GB VRAM (recomendado 12 GB).
* **Software:**
  * **Node.js:** Versión $\ge 18.0.0$ (recomendado 20+ LTS).
  * **Python:** Versión $\ge 3.10$ y $\le 3.13$ (probado en Python 3.13 con soporte PyTorch CUDA).
  * **FFmpeg:** Instalado y accesible en el `PATH` del sistema.
* **Cuentas y Claves:**
  * Token de Bot de Discord con permisos de Voz y los siguientes Gateway Intents: `Guilds`, `GuildVoiceStates`, `GuildMembers`.
  * Clave de API de Google GenAI (`GEMINI_API_KEY`).
  * *(Opcional)* Clave gratuita de Groq (`GROQ_API_KEY`) u OpenRouter (`OPENROUTER_API_KEY`), u Ollama local (`OLLAMA_HOST`), como respaldo LLaMA.

---

## 🚀 Instalación y Configuración Paso a Paso

### 1. Clonar el Repositorio
```bash
git clone https://github.com/Saframa/Analizador-de-personalidad-discord.git
cd Analizador-de-personalidad-discord
```

### 2. Configurar el Grabador de Voz (Node.js)
```bash
cd services/voice-recorder
npm install
npm run build
cp .env.example .env
```
Edita `services/voice-recorder/.env`:
```env
DISCORD_TOKEN=tu_token_de_discord_aqui
MIN_USERS_TO_RECORD=2
DEBOUNCE_LEAVE_SECONDS=30
ROTATION_INTERVAL_MINUTES=15
STORAGE_DIR=../../storage
```

### 3. Configurar el Pipeline de IA (Python)
```bash
cd ../ai-pipeline
python -m venv .venv
# En Windows PowerShell:
.venv\Scripts\Activate.ps1
# En Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```
Edita `services/ai-pipeline/.env`:
```env
GEMINI_API_KEY=tu_gemini_api_key_aqui
GEMINI_MODEL=gemini-2.5-flash

# Respaldo LLaMA (opcional)
GROQ_API_KEY=tu_groq_api_key_aqui
LLAMA_MODEL=llama-3.3-70b-versatile

# Motor de voz: auto | voicestudio | f5-tts | mock
TTS_ENGINE=auto
VOICESTUDIO_API_URL=http://127.0.0.1:3900
```

### 4. Configurar el Dashboard de Escritorio (opcional)
```bash
cd ../desktop-gui
npm install
npm run dev
```
También podés usar `iniciar_gui.bat` desde la raíz del repo.

---

## 🏃 Modo de Operación Recomendado (24/7 Autónomo)

Para dejar el sistema recolectando y analizando llamadas de forma continua durante meses sin intervención manual, abre dos terminales de PowerShell:

**Terminal 1 — Grabador de Discord:**
```powershell
cd services/voice-recorder
npm run start
```
*El bot vigilará los canales de voz, se conectará cuando haya $\ge 2$ amigos y grabará en bloques rotativos de 15 minutos.*

**Terminal 2 — Vigilante de IA en Segundo Plano:**
```powershell
cd services/ai-pipeline
python main.py watch --interval 15
```
*Detectará cada bloque nuevo de 15 minutos, lo transcribirá con Whisper en la RTX 4070, aislará la voz limpia, actualizará el perfil psicológico y multidimensional con Gemini, eliminará el audio pesado y mantendrá Windows despierto para procesar de noche.*

> **Atajo en Windows:** `iniciar_sistema.bat` abre ambos servicios en ventanas separadas. Alternativamente, desde el dashboard (`iniciar_gui.bat`) podés prender y apagar el grabador y el vigilante con un clic.

---

## 🛠️ Referencia Completa de Comandos CLI

El script `main.py` en `services/ai-pipeline/` ofrece herramientas completas de administración:

### Gestión de Usuarios (`main.py user`)
```bash
# Listar amigos registrados y estado de sus muestras de voz
python main.py user list

# Registrar un nuevo usuario con apodos y notas personales
python main.py user create --user-id 123456789012345678 --username usuario_ejemplo --display-name Alex --nicknames "alex,al" --notes "creador del proyecto, pide ideas web"

# Ver la ficha técnica y psicológica multidimensional completa
python main.py user show --user-id usuario_ejemplo

# Actualizar apodos o agregar nuevas notas
python main.py user update --user-id usuario_ejemplo --add-notes "juega los fines de semana"

# Ver las palabras más frecuentes del diccionario léxico
python main.py user vocab
```

### Gemelo Digital y Chat Réplica (`main.py chat`)
```bash
# Chat conversacional de texto con el gemelo de un participante
python main.py chat --user-id usuario_ejemplo

# Hablarle al gemelo como otro participante registrado (adapta trato, apodos y confianza)
python main.py chat --user-id usuario_ejemplo --as otro_usuario

# Chat interactivo con respuestas habladas por voz clonada (F5-TTS)
python main.py chat --user-id usuario_ejemplo --voice --play

# Pregunta directa no interactiva
python main.py chat --user-id usuario_ejemplo --prompt "¿Qué hacés bo? ¿Sale jugar a algo?"
```

### Síntesis de Voz Standalone (`main.py tts`)
```bash
# Sintetizar cualquier texto arbitrario con la voz clonada de un participante
python main.py tts --user-id usuario_ejemplo --text "Bo, mirá que el sistema quedó flama de verdad." --play
```

### Procesamiento y Perfilado Manual
```bash
# Procesar manualmente una sesión específica (STT + Silero VAD + Muestras 60s)
python main.py process --session 2026-09-25_00-00-18

# Ejecutar el perfilado psicológico sobre una sesión transcripta
python main.py profile --session 2026-09-25_00-00-18

# Ver los hilos de conversación y quién le responde a quién (0 tokens)
python main.py context --session 2026-09-25_00-00-18

# Procesar y perfilar en lote todas las sesiones acumuladas
python main.py process-all

# Recalcular palabras totales y gustos/aversiones desde todo el historial
python scripts/process_all_preferences_and_words.py
```

---

## 🧪 Ejecución de Pruebas Automatizadas

El proyecto cuenta con **124 pruebas automatizadas** que garantizan la integridad de los contratos de datos, el procesamiento de audio, la lógica de grafos, la base de datos, la API, el fallback LLaMA y la compilación del gemelo digital.

```bash
# Ejecutar suite de Python (121 pruebas)
cd services/ai-pipeline
python -m pytest tests/ -v

# Ejecutar suite de Node.js (3 pruebas)
cd ../voice-recorder
npm test
```

---

## 🔒 Consentimiento, Privacidad y Uso Responsable

Dado que este proyecto procesa audio de llamadas de voz, genera perfiles conductuales y realiza síntesis/clonación de voz, su operación está sujeta a las siguientes pautas técnicas y de uso:

* **Consentimiento explícito e informado:** El bot está diseñado exclusivamente para servidores privados entre participantes que conocen su funcionamiento y otorgan su consentimiento previo. El bot aparece como miembro conectado dentro del canal de voz en todo momento mientras graba (no opera de forma oculta).
* **Minimización y purga automática de audios:** Tras transcribir y extraer métricas de una sesión, el componente `Audio Purger` elimina los archivos `.ogg` crudos de la llamada (dejando únicamente un marcador `.purged`) y conserva solo los datos estructurados y una muestra limpia de 60 segundos para el motor TTS local.
* **Almacenamiento 100% local y fuera de Git:** Todos los audios, transcripciones, perfiles (`profile.json`), muestras de voz y la base SQLite (`storage/profiler.db`) se almacenan localmente en `storage/`, directorio excluido del control de versiones mediante `.gitignore`.
* **Control y baja de datos:** Cualquier participante puede solicitar no ser registrado o pedir la eliminación completa de sus muestras de voz (`storage/clean_samples/<USER_ID>/`), su perfil (`storage/profiles/<USER_ID>/`) y sus registros en `storage/profiler.db`.
* **Uso de APIs externas y credenciales:** Los tokens de acceso (`DISCORD_TOKEN`, `GEMINI_API_KEY`, `GROQ_API_KEY`) se gestionan exclusivamente mediante archivos `.env` locales ignorados por Git. La transcripción (`faster-whisper`) y la síntesis de voz (`VoiceStudio` / `F5-TTS`) corren localmente en GPU sin enviar audios a servicios externos de clonación en la nube.
* **Uso experimental de TTS:** La clonación de voz tiene fines exclusivamente experimentales y recreativos entre participantes que consienten; no debe utilizarse para suplantación de identidad ni fuera del ámbito privado acordado.

---

## 📚 Documentación Adicional

* [Guía de Arquitectura, Operaciones y Referencia Técnica](docs/guides/architecture_and_operations.md)
* [ADR-001: Arquitectura Desacoplada y Contratos de Datos](docs/adr/ADR-001-decoupled-data-contracts.md)
* [Contrato A: Esquema de Metadata de Sesión](docs/specs/session_metadata.schema.json)
* [Contrato B: Esquema de Transcripción](docs/specs/transcript.schema.json)
* [Contrato C: Esquema de Perfil de Usuario Multidimensional](docs/specs/user_profile.schema.json)

---

## 📄 Licencia

Este proyecto está bajo la licencia MIT. Consulta el archivo `LICENSE` para más detalles.
