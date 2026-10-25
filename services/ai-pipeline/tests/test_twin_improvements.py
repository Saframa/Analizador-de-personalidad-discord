"""
Test Suite: Mejoras de fidelidad del Gemelo Digital.
Cubre el filtrado de alucinaciones de Whisper, la recuperación de ejemplos por turno,
el vocabulario distintivo, la traducción de handles a nombres, el interlocutor,
la plantilla en positivo, la descripción conductual del Big Five y el pipeline de chat.
"""

import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core.contracts.models import (
    BigFiveTraits,
    CommunicationStyle,
    DialectMarkers,
    GroupRole,
    SocialDynamics,
    TraitEvaluation,
    UserPreferences,
    UserProfile,
)
from core.twin import chat_session
from core.twin.chat_session import DigitalTwinChat, clean_reply
from core.twin.compiler import build_name_lookup, compile_twin_prompt, describe_big_five
from core.twin.corpus import (
    distinctive_vocabulary,
    is_whisper_hallucination,
    load_dialogue_pairs,
    retrieve_relevant_pairs,
    select_representative_pairs,
)
from core.twin.llama_client import LlamaClient


def make_profile(user_id, username, display_name=None, **overrides):
    trait = TraitEvaluation(score=0.5, confidence=0.8, evidence_quotes=[])
    data = dict(
        version="1.0.0",
        user_id=user_id,
        username=username,
        display_name=display_name,
        last_updated=datetime.now(timezone.utc),
        total_sessions_analyzed=3,
        total_speaking_seconds=100.0,
        big_five=BigFiveTraits(
            openness=trait,
            conscientiousness=trait,
            extraversion=trait,
            agreeableness=trait,
            neuroticism=trait,
        ),
        communication_style=CommunicationStyle(
            avg_words_per_turn=9.0,
            cadence="rapido",
            interruption_ratio=0.1,
            humor_type="ironía cómplice",
        ),
        group_role=GroupRole(
            primary_role="El Conductor",
            description="Mantiene viva la charla.",
            conflict_style="chicanas amistosas",
        ),
        dialect_markers=DialectMarkers(
            rioplatense_frequency=0.3,
            favorite_slang=[],
            discourse_fillers=["che"],
        ),
    )
    data.update(overrides)
    return UserProfile(**data)


def utt(i, user_id, username, start, text):
    return {
        "id": i,
        "user_id": user_id,
        "username": username,
        "start_time": start,
        "end_time": start + 2.0,
        "duration": 2.0,
        "text": text,
        "confidence": 0.9,
        "overlapping_speakers": [],
    }


def write_session(storage, session_id, utterances):
    session_dir = storage / "raw_sessions" / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "transcript.json").write_text(
        json.dumps({"session_id": session_id, "utterances": utterances}), encoding="utf-8"
    )


@pytest.fixture
def storage(tmp_path):
    """Storage con una sesión que mezcla pares buenos, alucinaciones y pares sin contenido."""
    write_session(tmp_path, "2026-10-01_22-00-00", [
        utt(1, "f1", "tinixx8917", 0.0, "Subtítulos por la comunidad de Amara.org"),
        utt(2, "me", "saframa", 2.5, "Sí, está el palo todo vacío."),
        utt(3, "f2", "garmadius", 10.0, "¡Ay!"),
        utt(4, "me", "saframa", 12.5, "¿Esto te va a ganar jugar?"),
        utt(5, "f1", "tinixx8917", 20.0, "¿Jugamos una de Rocket League esta noche?"),
        utt(6, "me", "saframa", 22.5, "De una, pero la Rocket League la jugamos después de cenar."),
        utt(7, "f2", "garmadius", 30.0, "¿Cómo te fue en el parcial de física?"),
        utt(8, "me", "saframa", 32.5, "Horrible bo, el parcial de física me mató."),
    ])
    write_session(tmp_path, "2026-10-02_22-00-00", [
        utt(1, "f2", "garmadius", 0.0, "¿Viste el capítulo nuevo de Bleach?"),
        utt(2, "me", "saframa", 2.5, "Todavía no, no me hagas spoiler de Bleach."),
        utt(3, "f1", "tinixx8917", 10.0, "no no no no no no no no"),
        utt(4, "me", "saframa", 12.5, "Gracias por ver el video, suscríbete al canal."),
    ])
    return tmp_path


@pytest.fixture(autouse=True)
def reset_gemini_cooldown():
    chat_session._GEMINI_COOLDOWN_UNTIL = 0.0
    yield
    chat_session._GEMINI_COOLDOWN_UNTIL = 0.0


def unavailable_llama():
    llama = MagicMock(spec=LlamaClient)
    llama.is_available.return_value = False
    return llama


# ------------------------------------------------------------------
# 1. Alucinaciones de Whisper y calidad de ejemplos
# ------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Subtítulos por la comunidad de Amara.org",
    "Subtítulos realizados por la comunidad",
    "Gracias por ver el video",
    "¡Suscríbete al canal!",
    "no no no no no no no no",
    "   ",
])
def test_detects_whisper_hallucinations(text):
    assert is_whisper_hallucination(text)


def test_real_phrases_are_not_hallucinations():
    assert not is_whisper_hallucination("Horrible bo, el parcial de física me mató.")
    assert not is_whisper_hallucination("no, no sé")


def test_load_dialogue_pairs_drops_noise(storage):
    pairs = load_dialogue_pairs(str(storage), "me")
    contexts = [p["context"] for p in pairs]
    replies = [p["reply"] for p in pairs]

    assert not any("Amara" in c for c in contexts)
    assert "¡Ay!" not in contexts  # contexto sin contenido
    assert not any("suscríbete" in r.lower() for r in replies)
    assert "Horrible bo, el parcial de física me mató." in replies
    assert len(pairs) == 3


def test_questions_with_coherent_replies_score_higher(storage):
    pairs = load_dialogue_pairs(str(storage), "me")
    best = max(pairs, key=lambda p: p["score"])
    assert "?" in best["context"]


def test_select_representative_pairs_spreads_sessions(storage):
    pairs = load_dialogue_pairs(str(storage), "me")
    chosen = select_representative_pairs(pairs, 2)
    assert len(chosen) == 2
    assert len({p["session_id"] for p in chosen}) == 2


# ------------------------------------------------------------------
# 2. Recuperación de ejemplos relevantes por turno
# ------------------------------------------------------------------

def test_retrieve_relevant_pairs_matches_topic(storage):
    pairs = load_dialogue_pairs(str(storage), "me")
    found = retrieve_relevant_pairs(pairs, "che, ¿te pinta un rocket league?", k=1)
    assert len(found) == 1
    assert "Rocket League" in found[0]["reply"]

    assert retrieve_relevant_pairs(pairs, "hola", k=3) == []


def test_turn_prompt_includes_relevant_moments(storage):
    profile = make_profile("me", "saframa", "Marce")
    chat = DigitalTwinChat(
        profile=profile,
        base_storage_dir=str(storage),
        few_shot_dialogues=[],
        mock=True,
        llama_client=unavailable_llama(),
    )
    chat.history.append({"role": "user", "text": "¿Ya viste lo nuevo de Bleach?"})
    prompt = chat.build_turn_prompt()

    assert "MOMENTOS DE TUS LLAMADAS PARECIDOS" in prompt
    assert "no me hagas spoiler de Bleach" in prompt
    assert "MOMENTOS DE TUS LLAMADAS PARECIDOS" not in chat.system_prompt


# ------------------------------------------------------------------
# 3. Vocabulario distintivo
# ------------------------------------------------------------------

def test_distinctive_vocabulary_skips_stopwords():
    vocab = {"no": 4686, "sí": 1898, "qué": 1178, "la": 805, "boludo": 567, "ahí": 506, "rocket": 40, "x": 99, "ta": 3}
    words = distinctive_vocabulary(vocab)
    assert words == ["boludo", "rocket"]


# ------------------------------------------------------------------
# 4. Nombres en lugar de handles de Discord
# ------------------------------------------------------------------

def test_handles_are_translated_to_names():
    friend = make_profile("f1", "quanlinglingdingle7203", "Quan")
    other = make_profile("f2", "garmadius", None, nicknames=["Suna"])
    profile = make_profile(
        "me", "saframa", "Marce",
        social_dynamics=SocialDynamics(
            closest_friends=["quanlinglingdingle7203", "garmadius"],
            teasing_targets=["quanlinglingdingle7203", "garmadius"],
        ),
    )
    lookup = build_name_lookup([friend, other, profile])
    prompt = compile_twin_prompt(
        profile,
        few_shot_dialogues=[{"friend": "garmadius", "context": "¿Jugamos?", "reply": "Dale, en un rato."}],
        name_lookup=lookup,
    )

    assert "quanlinglingdingle7203" not in prompt
    assert "a los que además chicaneás con confianza: Quan, Suna" in prompt
    assert "Otros amigos cercanos" not in prompt  # listas idénticas se unifican
    assert 'Suna: "¿Jugamos?"' in prompt


# ------------------------------------------------------------------
# 5. Interlocutor
# ------------------------------------------------------------------

def test_prompt_knows_who_is_talking():
    friend = make_profile(
        "f2", "garmadius", "Suna",
        nicknames=["Suna", "Garma"],
        preferences=UserPreferences(likes=["Rocket League"], dislikes=[]),
    )
    profile = make_profile(
        "me", "saframa", "Marce",
        social_dynamics=SocialDynamics(closest_friends=["garmadius"], teasing_targets=["garmadius"]),
    )
    prompt = compile_twin_prompt(profile, interlocutor=friend)

    assert "Te está escribiendo Suna (le dicen Garma)" in prompt
    assert "Es de tus amigos más cercanos." in prompt
    assert "Con Suna tenés confianza para chicanear." in prompt
    assert "Sabés que le gusta: Rocket League." in prompt


def test_interlocutor_equal_to_twin_is_ignored():
    profile = make_profile("me", "saframa", "Marce")
    prompt = compile_twin_prompt(profile, interlocutor=profile)
    assert "CON QUIÉN ESTÁS HABLANDO" not in prompt


# ------------------------------------------------------------------
# 6. Plantilla en positivo y regla técnica única
# ------------------------------------------------------------------

def test_template_has_no_shouted_prohibitions():
    prompt = compile_twin_prompt(make_profile("me", "saframa", "Marce"))
    for banned in ["PROHIBIDO", "NUNCA", "⚠️", "ordenador", "chido", "codeando"]:
        assert banned not in prompt
    assert prompt.count("informática") == 1


def test_tech_profile_skips_tech_rule():
    profile = make_profile("me", "saframa", "Marce", notes=["es programador web"])
    prompt = compile_twin_prompt(profile)
    assert "La informática no es lo tuyo" not in prompt


# ------------------------------------------------------------------
# 7. Big Five como conducta, sin números
# ------------------------------------------------------------------

def test_big_five_described_as_behavior():
    profile = make_profile("me", "saframa", "Marce")
    profile.big_five.extraversion = TraitEvaluation(score=0.88, confidence=0.9, evidence_quotes=[])
    profile.big_five.neuroticism = TraitEvaluation(score=0.9, confidence=0.1, evidence_quotes=[])
    lines = describe_big_five(profile.big_five)
    prompt = compile_twin_prompt(profile)

    assert any("Hablador y con energía" in line for line in lines)
    assert not any("tilteás" in line for line in lines)  # confianza insuficiente
    assert "0.88" not in prompt and "0.50" not in prompt


# ------------------------------------------------------------------
# 8. Pipeline de chat: limpieza, thinking, etiqueta del modelo, caché de la API
# ------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Marce: ta, de una", "ta, de una"),
    ('"ni idea che"', "ni idea che"),
    ("*se ríe* jajaja sos un perro 😂", "jajaja sos un perro"),
    ("dale, voy\nSuna: buenísimo", "dale, voy"),
    ("saframa (Marce): todo bien", "todo bien"),
])
def test_clean_reply(raw, expected):
    assert clean_reply(raw, ["saframa", "Marce", "Suna"]) == expected


def _gemini_chat(model_name):
    profile = make_profile("me", "saframa", "Marce")
    chat = DigitalTwinChat(
        profile=profile,
        api_key="fake_key",
        model_name=model_name,
        llama_client=unavailable_llama(),
    )
    response = MagicMock()
    response.text = "Marce: ta, todo bien"
    chat._client = MagicMock()
    chat._client.models.generate_content.return_value = response
    return chat


def test_gemini_25_flash_disables_thinking_and_sends_history():
    chat = _gemini_chat("gemini-2.5-flash")
    chat.send_message("hola")
    reply = chat.send_message("¿todo bien?")

    assert reply == "ta, todo bien"
    assert chat.backend_used == "Gemini · gemini-2.5-flash"
    kwargs = chat._client.models.generate_content.call_args.kwargs
    assert kwargs["config"].thinking_config.thinking_budget == 0
    roles = [c.role for c in kwargs["contents"]]
    assert roles == ["user", "model", "user"]


def test_gemini_pro_keeps_thinking():
    chat = _gemini_chat("gemini-2.5-pro")
    chat.send_message("hola")
    kwargs = chat._client.models.generate_content.call_args.kwargs
    assert kwargs["config"].thinking_config is None


def test_backend_label_reports_real_llama_provider():
    llama = MagicMock(spec=LlamaClient)
    llama.is_available.return_value = True
    llama.chat.return_value = "acá ando"
    llama.last_provider = "OpenRouter"
    llama.last_model = "meta-llama/llama-3.3-70b-instruct:free"
    chat = DigitalTwinChat(profile=make_profile("me", "saframa"), backend="llama", llama_client=llama)

    chat.send_message("¿qué hacés?")
    assert chat.backend_used == "OpenRouter · meta-llama/llama-3.3-70b-instruct:free"


def test_api_rebuilds_twin_when_profile_changes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import api.server as server

    profile_dir = tmp_path / "profiles" / "me"
    profile_dir.mkdir(parents=True)
    profile_path = profile_dir / "profile.json"
    profile_path.write_text(make_profile("me", "saframa", "Marce").model_dump_json(), encoding="utf-8")

    class OfflineChat(DigitalTwinChat):
        def __init__(self, **kwargs):
            super().__init__(mock=True, llama_client=unavailable_llama(), **kwargs)

    monkeypatch.setattr(server, "DigitalTwinChat", OfflineChat)
    monkeypatch.setattr(server, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(server, "find_profile_path", lambda uid: str(profile_path) if uid == "me" else None)
    monkeypatch.setattr(server, "_chat_sessions", {})
    client = TestClient(server.app)

    client.post("/api/chat/me", json={"message": "hola"})
    first_chat = server._chat_sessions["me_auto_"]

    stat = os.stat(profile_path)
    os.utime(profile_path, (stat.st_atime, stat.st_mtime + 60))
    res = client.post("/api/chat/me", json={"message": "¿seguís ahí?"})

    second_chat = server._chat_sessions["me_auto_"]
    assert second_chat is not first_chat
    assert len(res.json()["history"]) == 4  # se conservó la conversación previa


# ------------------------------------------------------------------
# Ajustes con datos reales: listas acotadas, lore limpio, detección técnica
# ------------------------------------------------------------------

def test_markers_are_capped_and_ordered_by_frequency():
    fillers = [f"muletilla{i}" for i in range(30)] + ["che", "Che", "bo"]
    slang = [f"modismo{i}" for i in range(50)] + ["boludo", "che"]
    vocab = {"che": 300, "bo": 200, "boludo": 500, **{f"muletilla{i}": 1 for i in range(30)}, **{f"modismo{i}": 1 for i in range(50)}}
    profile = make_profile(
        "me", "saframa",
        dialect_markers=DialectMarkers(
            rioplatense_frequency=0.3,
            favorite_slang=slang,
            discourse_fillers=fillers,
            vocabulary_frequencies=vocab,
        ),
    )
    prompt = compile_twin_prompt(profile)
    filler_line = next(l for l in prompt.splitlines() if l.startswith("- Muletillas tuyas:"))
    slang_line = next(l for l in prompt.splitlines() if l.startswith("- Expresiones tuyas:"))

    assert filler_line.startswith("- Muletillas tuyas: che, bo,")
    assert len(filler_line.split(":")[1].split(",")) == 8
    assert slang_line.startswith("- Expresiones tuyas: boludo,")
    assert "che" not in slang_line  # ya figura como muletilla
    assert len(slang_line.split(":")[1].split(",")) == 10


def test_lore_drops_hallucinations_and_analyzer_notes():
    from core.contracts.models import GroupLore

    profile = make_profile(
        "me", "saframa",
        group_lore=GroupLore(external_entities=["Discord", "Amara.org", "juego (contexto implícito)", "rival (mencionado por garmadius)"]),
        preferences=UserPreferences(likes=["Nada (canción de Moana)"], dislikes=[]),
    )
    prompt = compile_twin_prompt(profile)
    assert "Gente, juegos y cosas que nombran seguido: Discord, juego, rival." in prompt
    assert "Amara" not in prompt
    assert "Nada (canción de Moana)" in prompt


def test_tech_detected_from_likes():
    profile = make_profile("me", "saframa", preferences=UserPreferences(likes=["GeneXus"], dislikes=[]))
    prompt = compile_twin_prompt(profile)
    assert "La informática no es lo tuyo" not in prompt
