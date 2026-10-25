"""
Unit Tests para la Normalización y Limpieza de Preferencias (Likes & Dislikes).
"""

import pytest
from core.profiler.preference_cleaner import clean_preference_entity, clean_preferences_dict
from core.profiler.profile_synthesizer import synthesize_preferences
from core.contracts.models import UserPreferences
from core.profiler.gemini_analyzer import GeminiSessionEvaluation


def test_clean_preference_entity_discards_junk():
    junk_examples = [
        "Porque con el control 3",
        "Y me",
        "Todavía",
        "Va de bleach",
        "El ícone cambia a negro",
        "pensar en la pregunta",
        "Hermano",
        "ocho horas de trabajo",
        "las ocho horas de trabajo",
        "Tecnología",
        "Porra",
        "303",
        "123",
        "a mí",
        "esto",
        "que paja",
        "paja",
        "un asco",
    ]
    for junk in junk_examples:
        assert clean_preference_entity(junk) is None, f"Debería descartar: {junk}"


def test_clean_preference_entity_accepts_and_canonicalizes():
    valid_examples = [
        ("Bleach", "Bleach"),
        ("Rocket League", "Rocket League"),
        ("el helado", "Helado"),
        ("la manteca", "Manteca"),
        ("el color rojo", "Color rojo"),
        ("rojo", "Color rojo"),
        ("Afeitarme", "Afeitarse"),
        ("Afeitarse", "Afeitarse"),
        ("omelette con avena", "Omelette con avena"),
        ("mouse pesados", "Mouse pesados"),
        ("malzahar", "Malzahar (campeón LoL)"),
        ("fizz", "Fizz (campeón LoL)"),
    ]
    for raw, expected in valid_examples:
        res = clean_preference_entity(raw)
        assert res == expected, f"Para '{raw}' se esperaba '{expected}', obtuvo '{res}'"


def test_clean_preferences_dict_removes_contradictions_and_limits():
    likes = ["Bleach", "Rocket League", "Todavía", "Afeitarme", "Afeitarse", "Malzahar"]
    dislikes = ["Malzahar", "Y me", "Manteca", "Porque con el control 3"]

    clean_likes, clean_dislikes = clean_preferences_dict(likes, dislikes)

    # Malzahar no puede estar en likes si está en dislikes
    assert "Malzahar (campeón LoL)" in clean_dislikes
    assert "Malzahar (campeón LoL)" not in clean_likes

    # Descarte de basura
    assert "Todavía" not in clean_likes
    assert "Y me" not in clean_dislikes
    assert "Porque con el control 3" not in clean_dislikes

    # Deduplicación y normalización
    assert "Afeitarse" in clean_likes
    assert clean_likes.count("Afeitarse") == 1
    assert "Bleach" in clean_likes
    assert "Rocket League" in clean_likes
    assert "Manteca" in clean_dislikes


def test_synthesize_preferences_purges_noise():
    prev = UserPreferences(
        likes=["Bleach", "Todavía", "Hermano"],
        dislikes=["Malzahar", "Y me"]
    )
    # Nueva evaluación
    eval_mock = GeminiSessionEvaluation.model_construct(
        likes=["Rocket League", "Porque con el control 3"],
        dislikes=["Manteca"]
    )
    res = synthesize_preferences(prev, eval_mock)

    assert "Todavía" not in res.likes
    assert "Hermano" not in res.likes
    assert "Porque con el control 3" not in res.likes
    assert "Y me" not in res.dislikes
    assert "Bleach" in res.likes
    assert "Rocket League" in res.likes
    assert "Manteca" in res.dislikes
