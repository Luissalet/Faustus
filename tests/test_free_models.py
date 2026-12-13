"""The "free models only" rule shared by the model picker and GET /api/models?free_only=true."""
from src import free_models


def test_local_endpoint_models_are_free():
    assert free_models.is_free_model("qwen3:8b", "http://127.0.0.1:11434/v1")
    assert free_models.is_free_model("deepseek", "http://192.168.0.185:8888/v1")


def test_cloud_models_are_free_only_as_free_variants_or_zero_price():
    url = "https://openrouter.ai/api/v1"
    assert free_models.is_free_model("meta-llama/llama-3.3-70b-instruct:free", url)
    assert not free_models.is_free_model("anthropic/some-model", url)
    assert free_models.is_free_model("x/y", url, pricing={"prompt": "0", "completion": 0})
    assert not free_models.is_free_model("x/y", url, pricing={"prompt": "0.000001", "completion": 0})
    assert not free_models.is_free_model("x/y", url, pricing={"prompt": "n/a"})


def _items():
    return [
        {"url": "https://openrouter.ai/api/v1", "endpoint_id": "or",
         "models": ["a/paid", "b/model:free"], "models_display": ["Paid", "Free B"],
         "models_extra": ["c/extra:free", "d/extra"], "models_extra_display": ["C", "D"]},
        {"url": "https://api.example.com/v1", "endpoint_id": "cloud", "models": ["paid-only"], "models_display": ["P"]},
        {"url": "http://localhost:11434/v1", "endpoint_id": "ollama", "models": ["llama3"], "models_display": ["llama3"]},
    ]


def test_annotate_marks_free_models_and_keeps_everything_by_default():
    items = _items()
    out = free_models.annotate_items(items)
    assert [r["endpoint_id"] for r in out] == ["or", "cloud", "ollama"]
    assert out[0]["free_models"] == ["b/model:free"] and out[0]["is_local"] is False
    assert out[2]["free_models"] == ["llama3"] and out[2]["is_local"] is True
    assert "free_models" not in items[0]  # the cached response is not modified


def test_free_only_drops_paid_models_and_empty_endpoints_keeping_lists_aligned():
    out = free_models.annotate_items(_items(), free_only=True)
    assert [r["endpoint_id"] for r in out] == ["or", "ollama"]
    assert out[0]["models"] == ["b/model:free"] and out[0]["models_display"] == ["Free B"]
    assert out[0]["models_extra"] == ["c/extra:free"] and out[0]["models_extra_display"] == ["C"]
