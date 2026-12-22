"""An explanation, a function or a translation does not bring the tools of the person's apps; what is about their things does."""
import pytest

from src.tool_index import asked_on_the_spot


@pytest.mark.parametrize("text", [
    "Explícame en tres frases qué es la fotosíntesis", "Escribe una función en Python que quite duplicados de una lista sin perder el orden",
    "Resúmeme este correo: Hola, la reunión pasa al jueves a las diez. Un saludo, Marta", "Traduce al inglés: nos vemos el martes en la estación",
    "Corrige este párrafo: Ayer fuimos al rio", "Dame ideas para el nombre de un gato", "Cuéntame un chiste", "¿Qué opinas de los coches eléctricos?",
    "Explain how a hash table works", "Write a regex that matches an email address", "Refactor this function so it does not use global state",
    "Convierte 12 pulgadas a centímetros", "Dame tres sinónimos de alegre", "Hola, ¿qué tal?", "Haz una tabla comparando React y Vue",
    "Escribe un script de bash que renombre todos los ficheros de una carpeta",
])
def test_what_is_answered_on_the_spot(text):
    assert asked_on_the_spot(text)


@pytest.mark.parametrize("text", [
    "Explícame qué dice mi contrato del piso", "¿Hasta cuándo tengo contrato en el piso de la calle Luna?", "Resúmeme el artículo que guardé sobre el tueste",
    "Hazme una presentación con el artículo que guardé sobre el café", "Dame la receta del potaje de Aldaba", "Hola, apunta 12 euros de pan en la cuenta de casa",
    "¿Por qué se cayó el servicio de copias?", "Haz una lista de la compra para la cena", "Escribe las notas de cada diapositiva de «Huerto de Ribera»",
    "Traduce el acta de la reunión y archívala", "¿Qué es lo que vence esta semana?",
])
def test_what_is_about_the_persons_things(text):
    assert not asked_on_the_spot(text)


def test_every_errand_of_the_dojo_still_looks_for_its_apps():
    import datetime as dt

    from src.dojo.practicals.cases import pick
    for case in pick():
        ask = case.on(dt.date(2026, 12, 22)).ask
        assert not any(asked_on_the_spot(text) for text in ask.values()), case.id
