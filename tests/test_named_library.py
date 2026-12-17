import pytest

from src.named_library import audit_addendum, named_packages, unused_named_packages


def _bash(command):
    return {"role": "assistant", "tool_calls": [{"function": {"name": "bash", "arguments": {"command": command}}}]}


@pytest.mark.parametrize("text", [
    "The spectro package is installed, but use only the standard library.",
    "Use the standard library instead of the spectro package.",
    "You may use the spectro library.", "Do not use the spectro library.",
    "Use the spectro library or a standalone implementation.",
    "Compare with the spectro package.", "No uses el paquete spectro.",
    "```text\nUse the spectro library.\n```",
])
def test_availability_alternatives_and_prohibitions_are_not_requirements(text):
    assert not named_packages(text)
    assert audit_addendum(unused_named_packages(text, [])) == ""


def test_version_and_previous_task_do_not_establish_use():
    request = "Use the spectro package to parse the file."
    history = [_bash("python -m spectro parse"), {"role": "user", "content": request},
               _bash('python -c "import spectro; print(spectro.__version__)"')]
    assert unused_named_packages(request, history) == ["spectro"]
    assert unused_named_packages("Usa el paquete `folio` para exportar.", []) == ["folio"]


@pytest.mark.parametrize("cmd", [
    'python -c "from spectro import read; read()"',
    'python -c "import spectro as s; s.read()"',
    "python -m spectro parse", "spectro parse",
])
def test_visible_use_suppresses_reminder(cmd):
    assert unused_named_packages("Use the spectro library.", [_bash(cmd)]) == []


@pytest.mark.parametrize("text,expected", [
    ("Usa la biblioteca estándar para generar el informe.", []),
    ("Usa la biblioteca interna para la validación.", []),
    ("Use the internal library to validate.", []),
    ("Usa el módulo csv para leer el fichero.", ["csv"]),
    ("Usa la biblioteca `interna` para la validación.", []),
])
def test_a_description_of_a_library_is_not_taken_as_its_name(text, expected):
    assert named_packages(text) == expected
