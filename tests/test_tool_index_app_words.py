"""With the encoder too busy to answer, the apps of a request are found by the words of their own tools."""
from src.tool_index import ToolIndex

KITCHEN = {"find_recipes": "Find recipes by name or ingredient. Buscar recetas del recetario, cocina, platos.",
           "get_recipe": "One recipe with its steps. Receta con sus pasos e ingredientes.",
           "shopping_add_lines": "Add lines to the shopping list. Lista de la compra, ingredientes.",
           "proposal_open": "Start a proposal", "proposal_add": "Add changes", "proposal_ready": "Hand it over"}
MONEY = {"add_entry": "Record an expense or income. Apuntar un gasto, cuenta, categoría.",
         "search_entries": "Search the movements. Buscar gastos y movimientos de la cuenta.",
         "proposal_open": "Start a proposal"}
HUB = {"hub_things": "The things of every app", "hub_find": "Find anything", "hub_undo": "Undo a preview", "hub_undo_plan": "Preview of undoing", "hub_changes": "What agents did"}


def _index():
    index = ToolIndex.__new__(ToolIndex)
    index._lanes = []
    index._app_servers = {"cookhoard": "co", "ledger": "le", "hoardhub": "hu"}
    index._corpus = {"builtin": {}, "mcp": {f"mcp__{server}__{name}": f"{name}\n{text}" for server, tools in
                                          (("co", KITCHEN), ("le", MONEY), ("hu", HUB)) for name, text in tools.items()}}
    return index


def test_the_words_of_an_app_bring_its_first_tools():
    kit = _index().app_kit("Busca la receta de lentejas y mete los ingredientes en la lista de la compra", by_words=True)
    assert kit[0] == "mcp__hu__hub_find" and "mcp__hu__hub_things" not in kit and "mcp__co__find_recipes" in kit and "mcp__co__shopping_add_lines" in kit
    assert not any(name.startswith("mcp__le__") for name in kit)


def test_what_is_asked_of_any_app_goes_to_the_app_of_the_request():
    kit = _index().app_kit("Mira la receta de cocina, sus pasos y sus ingredientes, y déjame los cambios propuestos y yo decido", by_words=True)
    assert "mcp__co__proposal_open" in kit and "mcp__le__proposal_open" not in kit


def test_a_request_about_no_app_stays_as_it_was():
    assert _index().app_kit("Explícame qué es una función recursiva", by_words=True) == []
    assert _index().app_kit("Busca la receta de lentejas") == []          # with vectors, and none at hand
