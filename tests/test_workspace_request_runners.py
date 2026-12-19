"""Classify local test-runner orders through the normal agent request entry point."""

import pytest

import src.agent_loop as al


@pytest.mark.parametrize(("text", "local"), [
    # First and second reviews.
    ("¿Qué es Jest?", False),
    ("Explícame npm.", False),
    ("¿Para qué sirve pytest?", False),
    ("¿Qué significa tsc?", False),
    ("What is Jest?", False),
    ("Can you explain npm in simple words?", False),
    ("What does pytest do?", False),
    ("What is the difference between Jest and Vitest?", False),
    ("¿Cómo se usa npm para instalar dependencias?", False),
    ("¿Cuándo conviene ejecutar pytest?", False),
    ("¿Qué hace tsc al compilar?", False),
    ("¿Puedes explicar cómo ejecutar Jest?", False),
    ("How do I run pytest?", False),
    ("How does npm run scripts?", False),
    ("When should I run Jest?", False),
    ("Could you explain how to compile with tsc?", False),
    ("Run pytest.", True),
    ("Ejecuta pytest.", True),
    ("Run tsc.", True),
    ("Ejecuta tsc.", True),
    ("Run Jest.", True),
    ("Ejecuta Jest.", True),
    ("Then run pytest.", True),
    ("Use only the browser to inspect the page. Do not edit files. Then run pytest.", True),
    ("Use only the browser to inspect the page. Do not edit files. Then run npm test.", True),
    ("Explain how to run pytest.", False),
    ("Explícame cómo ejecutar pytest.", False),
    ("Tell me when to run Jest.", False),
    ("I want to know how to run pytest.", False),
    ("Can you run pytest?", True),
    ("¿Puedes ejecutar pytest?", True),
    ("Could you run the test suite with pytest?", True),
    ("Please run pytest and fix the failures.", True),
    ("Corre pytest y arregla lo que falle.", True),
    ("Run the tests.", True),
    ("Can you run the tests?", True),
    # Sentence boundaries, paths, connectors, and indirect questions.
    ("Me gustaría saber cuándo lanzar ruff.", False),
    ("Can you tell me how to invoke pnpm?", False),
    ("Write a short explanation of how to run ruff.", False),
    ("Run the check. Ruff is already available.", False),
    ("Me interesa si conviene ejecutar tsc. Luego avísame.", False),
    ("Please explain this example: 'Run pytest.'", False),
    ("Después, por favor, corre ruff.", True),
    ("Por favor, ¿podrías ejecutar tsc?", True),
    ("Now run `./tools/bin/ruff`.", True),
    ("One more thing. Then run the quick checks with vitest. Thanks.", True),
    # Existing coverage for browser-only turns and earlier runner cases.
    ("Use only the browser to inspect the page. Do not edit files.", False),
    ("Use only the browser to inspect the page. Do not edit files. Then report the counter.", False),
    ("Ejecuta pytest y dime qué falla.", True),
    ("Run ruff and mypy.", True),
    ("npm test", True),
    ("Read the npm build script.", True),
    ("Explícame npm", False),
    ("Should I run mypy before committing?", False),
    ("Cómo se ejecuta ruff", False),
    # Third review: quoted examples and browser clauses are not runner orders.
    ("Explain this example without running it:\nRun pytest.", False),
    ("Explain this documentation. Do not execute anything.\n```\nRun pytest.\n```", False),
    ("Use only the browser to inspect the page. Copy its heading exactly as shown:\nRun pytest.", False),
    ("Use only the browser to inspect the page. Check whether it mentions pytest.", False),
    ("Usa solo el navegador. Comprueba si la página menciona pytest.", False),
    ("npm runs scripts. What does that mean?", False),
    ("npm: how do I run scripts?", False),
    ("Do not run pytest.", False),
    ("Run the checks; pytest is already installed.", False),
    ("Describe the expected output; then run pytest.", True),
    ("- Run pytest", True),
    ("1. Run pytest", True),
    ("python -m pytest", True),
    # Ordinary file requests keep the installed classifier's behavior.
    ("Please delete the unused helper tools/example as part of the pytest cleanup.", False),
    ("Please delete tools/fixture as part of the pytest cleanup.", True),
    ("Please read the npm build script.", True),
    ('Please read "tools/test/pytest".', True),
    ("Please read the 'pytest test settings'.", True),
    ("Please run pytest.", True),
    # Governed targets, literal arguments, and quoted commands in either language.
    ("Run an analysis of whether pytest is mentioned.", False),
    ("Ejecuta una comprobación para saber si se menciona pytest.", False),
    ("Please, then npm test", True),
    ("Después, pytest -k smoke", True),
    ("Please run `pytest -k smoke`.", True),
    ("`pytest -k smoke`", False),
    ("Explain what `npm test` does.", False),
    ("Explain this example: Run npm test.", False),
    ("Explain this.\n> Run npm test.", False),
    ('"Use the browser. Run npm test."', False),
    ("Read these docs.\n~~~bash\nnpm test\n~~~", False),
    ("Look at the browser page. Run npm test.", True),
    ("How does npm run scripts? Then read tools/fixture.", True),
])
def test_test_runner_request_is_workspace_work(text, local):
    intent = al._classify_agent_request([{"role": "user", "content": text}], text)
    assert intent["workspace_work"] is local
    if local:
        assert "files" in intent["domains"]


@pytest.mark.parametrize("text", [
    "Use only the browser to inspect the page. Check whether it mentions pytest.",
    "Usa solo el navegador. Comprueba si la página menciona pytest.",
    "Explain this example without running it:\nRun pytest.",
    "Explain this documentation. Do not execute anything.\n```\nRun pytest.\n```",
    "How does npm run scripts?",
    "npm: how do I run scripts?",
])
def test_runner_reference_does_not_add_files_domain(text):
    intent = al._classify_agent_request([{"role": "user", "content": text}], text)
    assert "files" not in intent["domains"]
