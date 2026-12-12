"""Use the web owner for general searches while retaining native provider fallbacks."""
import logging


def search(query, count, transport=None):
    try:
        if transport is None:
            from src import family_services
            family_services.configure()
            transport = family_services.fam_web.search
        result = transport(query, limit=min(50, count), engines=["magellan"], timeout=21)
        if result.get("via") != "magellan":
            return []
        return [{"url": h["url"], "title": h.get("title", ""), "snippet": h.get("snippet", ""),
                 "_engine": h["engine"], "_engines": h["engine"].split("+"), "_via": "magellan"}
                for h in result["hits"][:count] if h.get("url") and h.get("engine")]
    except Exception:
        logging.getLogger(__name__).debug("Family provider unavailable", exc_info=True)
        return []
