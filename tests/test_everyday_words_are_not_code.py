"""A request about the person's own things is not read as coding work because of a word that also names code."""
import pytest

from src.agent_loop import _coding_only_by_everyday_words, _looks_like_workspace_coding_request


@pytest.mark.parametrize("text", [
    "Añade a la lista de la compra lo que falta", "Cambia el menú del jueves", "Pon la clase de cerámica en mi agenda", "Quita la tarea de la caldera",
    "He cambiado los horarios del taller en el proyecto. Pon al día la presentación que sacamos de ahí.", "Add the meeting notes to the project",
])
def test_words_of_any_day(text):
    assert _looks_like_workspace_coding_request(text) and _coding_only_by_everyday_words(text)


@pytest.mark.parametrize("text", [
    "Crea una app de recetas en Python", "Arregla el error del programa de cuentas", "Mira qué hay en el proyecto y arregla el bug", "Crea un script que lea el recibo",
    "Haz una web con mis recetas", "Cambia el menú en src/menu.tsx", "Añade un test a la lista de rutas del backend", "Fix the failing test", "Cambia el archivo del menú",
    "Pasa los tests", "Run the project's tests",
])
def test_code_is_still_code(text):
    assert not _coding_only_by_everyday_words(text)
