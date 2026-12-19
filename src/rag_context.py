"""One passage budget for the chat, retrieval preview and document answers."""

import os

CHAT_K = 5
CONTEXT_CHARS = 10000


def document_passages(rows, threshold):
    """Keep the original text for inspection, even when only a prefix fits."""
    passages = []
    for rank, row in enumerate(rows or [], 1):
        meta = row.get("metadata") or {}
        similarity = float(row.get("similarity") or 0.0)
        source = str(meta.get("source") or "")
        passages.append({
            "id": row.get("id"), "rank": rank, "text": row.get("document") or "",
            "filename": meta.get("filename") or os.path.basename(source) or source or "unknown",
            "source": source, "locator": meta.get("locator"), "chunk_id": meta.get("chunk_id"),
            "similarity": round(similarity, 4),
            "vector_similarity": row.get("vector_similarity"),
            "keyword_score": row.get("keyword_score"),
            "context_status": "below_threshold" if similarity < threshold else "eligible",
        })
    return passages


def pack_context(passages):
    """Annotate fresh passages and return the exact block sent to the model.

    Never count a file heading or separator as evidence. Reserve room for
    at least one character of the next passage before adding its heading.
    """
    block = ""
    truncated = False
    for row in passages:
        row.update(used=False, context_chars=0)
        if row["rank"] > CHAT_K:
            row["context_status"] = "rank_limit"
            continue
        if row.get("context_status") == "below_threshold":
            continue
        text = row["text"]
        if not text:
            row["context_status"] = "empty"
            continue
        prefix = "\n\n---\n\n" if block else "Relevant documents:\n\n"
        locator = f" {row['locator']}" if row.get("locator") else ""
        header = f"{prefix}[{row['filename']}{locator}]\n"
        available = CONTEXT_CHARS - len(block) - len(header)
        if truncated or available <= 0:
            row["context_status"] = "context_limit"
            truncated = True
            continue
        part = text[:available]
        block += header + part
        truncated = len(part) < len(text)
        row.update(used=True, context_chars=len(part), context_status="partial" if truncated else "full")
    return block + "\n[Truncated]" if block and truncated else block
