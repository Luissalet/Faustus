"""CMP-03 (seen live): a selection sent from the document panel is the user
pointing at the document, and a Spanish "reescribe este párrafo" is as much
a document edit as the English "rewrite this paragraph". Before this the
relevance gate (`_turn_targets_active_document`) was English-only, judged the
turn unrelated, and `suggest_document` failed with "No active document"."""
import pytest

from src.agent_loop import _turn_targets_active_document


class _Doc:
    current_content = "# Notas\n\nLa costa se vacía."
    title = "Notas del mar"
    language = "markdown"


def _rel(text, domains=()):
    return _turn_targets_active_document({"domains": set(domains)}, text, _Doc())


def test_naming_a_document_tool_or_the_selection_targets_the_document():
    assert _rel("Reescribe solo el fragmento seleccionado y propón el cambio con suggest_document")
    assert _rel("aclara esta selección")
    assert _rel("usa edit_document para cambiar el título")


def test_spanish_edit_verbs_with_a_text_unit_target_the_document():
    assert _rel("corrige el segundo párrafo")
    assert _rel("mejora esta frase")
    assert _rel("acorta la introducción")


def test_unrelated_turns_still_leave_the_document_alone():
    assert not _rel("quién soy")
    assert not _rel("busca noticias de hoy")
    assert not _rel("qué hora es en Tokio")


def test_no_document_is_never_relevant():
    assert not _turn_targets_active_document({"domains": {"documents"}}, "corrige el párrafo", None)


class _Chapter:
    id = "d7"
    title = "Capítulo 7. La lámpara"
    language = "markdown"
    current_content = "# 7. La lámpara\n\nInés subió los peldaños."


@pytest.mark.parametrize("message, meant", [
    ("Repasa el capítulo 7 esta noche. Quita adverbios.", True),
    ("¿Qué tal suena La lámpara?", True),
    ("Repasa los diálogos de esta escena", True),
    ("Quita los adverbios del texto", True),
    ("¿Qué tiempo hará el sábado en Zaragoza?", False),
    ("Busca un capítulo de una serie sobre faros", False),
    ("¿A qué hora cierra la lamparería?", False),
])
def test_naming_the_open_document_is_meaning_it(message, meant):
    from src.agent_loop import _turn_targets_active_document
    assert _turn_targets_active_document({"domains": set()}, message, _Chapter()) is meant


@pytest.mark.parametrize("message, meant", [
    ("Sugiere mejoras", True),
    ("¿Me sugieres algún cambio?", True),
    ("Propón mejoras, por favor.", True),
    ("Corrige las erratas", True),
    ("Repasa la ortografía y el estilo", True),
    ("Hazlo más corto", True),
    ("Tradúcelo al inglés", True),
    ("Sugiere un restaurante en Zaragoza", False),
    ("Sugiere mejoras para mi casa", False),
    ("Revisa el correo", False),
    ("Propón un nombre para el perro", False),
    ("Hazlo mañana y luego busca un vuelo barato a Lisboa para dos", False),
])
def test_a_bare_order_to_edit_means_the_open_document(message, meant):
    assert _rel(message) is meant


def test_the_same_words_are_about_the_code_in_a_project():
    assert not _turn_targets_active_document({"domains": {"files"}, "workspace_work": True}, "corrige los errores", _Doc())
