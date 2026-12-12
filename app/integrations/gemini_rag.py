import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple
from google import genai
from google.genai import types
from qdrant_client import QdrantClient
from qdrant_client.models import Filter, FieldCondition, MatchValue, PointStruct

from app.config.settings import settings

_genai_client: Optional[genai.Client] = None
_qdrant_client: Optional[QdrantClient] = None
_gemini_status_cache: Optional[Tuple[float, Dict[str, Any]]] = None


def get_genai_client() -> genai.Client:
    global _genai_client
    if _genai_client is None:
        if not settings.GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        _genai_client = genai.Client(api_key=settings.GEMINI_API_KEY)
    return _genai_client


def get_qdrant_client() -> QdrantClient:
    global _qdrant_client
    if _qdrant_client is None:
        kwargs: Dict[str, Any] = {"url": settings.QDRANT_URL}
        if settings.QDRANT_API_KEY:
            kwargs["api_key"] = settings.QDRANT_API_KEY
        _qdrant_client = QdrantClient(**kwargs)
    return _qdrant_client


def qdrant_status() -> Dict[str, Any]:
    try:
        client = get_qdrant_client()
        col = client.get_collection(settings.QDRANT_COLLECTION)
        return {
            "connected": True,
            "url": settings.QDRANT_URL,
            "collection": settings.QDRANT_COLLECTION,
            "collectionExists": True,
            "vectorCount": col.points_count or 0,
            "vectorSize": settings.EMBEDDING_DIMENSION,
            "distance": "Cosine",
        }
    except Exception as exc:
        return {
            "connected": False,
            "url": settings.QDRANT_URL,
            "collection": settings.QDRANT_COLLECTION,
            "collectionExists": False,
            "vectorCount": 0,
            "error": str(exc),
        }


def gemini_status(force: bool = False) -> Dict[str, Any]:
    global _gemini_status_cache
    now = time.time()
    if not force and _gemini_status_cache and (now - _gemini_status_cache[0]) < 30.0:
        return _gemini_status_cache[1]

    chat_model = settings.GEMINI_MODEL or "gemini-3.5-flash-lite"
    emb_model = settings.GEMINI_EMBEDDING_MODEL or "gemini-embedding-001"
    if not settings.GEMINI_API_KEY:
        res = {
            "configured": False,
            "connected": False,
            "status": "Not Configured",
            "chatModel": chat_model,
            "embeddingModel": emb_model,
            "error": "GEMINI_API_KEY is not configured",
        }
        _gemini_status_cache = (now, res)
        return res

    try:
        client = get_genai_client()
        client.models.generate_content(
            model=chat_model,
            contents="ping",
            config=types.GenerateContentConfig(max_output_tokens=4, temperature=0.0),
        )
        res = {
            "configured": True,
            "connected": True,
            "status": "Connected",
            "chatModel": chat_model,
            "embeddingModel": emb_model,
        }
    except Exception as exc:
        msg = str(exc)
        upper = msg.upper()
        if "API_KEY_INVALID" in upper or "401" in msg or "403" in msg or "PERMISSION_DENIED" in upper:
            st = "Invalid API Key"
        elif "429" in msg or "RESOURCE_EXHAUSTED" in upper or "QUOTA" in upper:
            st = "Rate Limited"
        elif "404" in msg or "NOT_FOUND" in upper:
            st = "Model Unavailable"
        else:
            st = "Connection Failed"
        res = {
            "configured": True,
            "connected": False,
            "status": st,
            "chatModel": chat_model,
            "embeddingModel": emb_model,
            "error": msg[:240],
        }
    _gemini_status_cache = (now, res)
    return res


def embed_text(text: str) -> List[float]:
    client = get_genai_client()
    resp = client.models.embed_content(
        model=settings.GEMINI_EMBEDDING_MODEL,
        contents=text,
        config=types.EmbedContentConfig(output_dimensionality=settings.EMBEDDING_DIMENSION),
    )
    if not resp.embeddings:
        return []
    return list(resp.embeddings[0].values)


def chunk_text(text: str, chunk_size: int = 1200, overlap: int = 200) -> List[str]:
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= chunk_size:
        return [clean]
    chunks: List[str] = []
    start = 0
    step = max(1, chunk_size - overlap)
    while start < len(clean):
        piece = clean[start : start + chunk_size].strip()
        if piece:
            chunks.append(piece)
        if start + chunk_size >= len(clean):
            break
        start += step
    return chunks


def index_kb_document(
    *,
    doc_id: str,
    organization_id: str,
    bot_id: str,
    title: str,
    content: str,
) -> int:
    pieces = chunk_text(content)
    if not pieces:
        return 0
    qc = get_qdrant_client()
    points: List[PointStruct] = []
    for idx, piece in enumerate(pieces):
        vec = embed_text(f"{title}\n{piece}")
        if not vec:
            continue
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{doc_id}:{idx}"))
        points.append(
            PointStruct(
                id=point_id,
                vector=vec,
                payload={
                    "organizationId": organization_id,
                    "botId": bot_id,
                    "knowledgeBaseId": doc_id,
                    "documentId": doc_id,
                    "title": title,
                    "content": piece,
                    "chunkIndex": idx,
                    "embeddingProvider": "gemini",
                    "embeddingModel": settings.GEMINI_EMBEDDING_MODEL,
                    "embeddingDimensions": settings.EMBEDDING_DIMENSION,
                    "isActive": True,
                },
            )
        )
    if points:
        qc.upsert(collection_name=settings.QDRANT_COLLECTION, points=points)
    return len(points)


def delete_kb_vectors(doc_id: str) -> None:
    try:
        qc = get_qdrant_client()
        qc.delete(
            collection_name=settings.QDRANT_COLLECTION,
            points_selector=Filter(
                must=[FieldCondition(key="documentId", match=MatchValue(value=doc_id))]
            ),
        )
    except Exception:
        pass


def retrieve_kb_chunks(
    organization_id: str,
    query: str,
    top_k: int = 5,
    bot_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    if not settings.RAG_ENABLED:
        return []
    try:
        vector = embed_text(query)
        if not vector:
            return []
        client = get_qdrant_client()
        must_conds = [FieldCondition(key="organizationId", match=MatchValue(value=organization_id))]
        if bot_id:
            must_conds.append(FieldCondition(key="botId", match=MatchValue(value=bot_id)))
        hits = client.search(
            collection_name=settings.QDRANT_COLLECTION,
            query_vector=vector,
            query_filter=Filter(must=must_conds),
            limit=top_k,
            score_threshold=min(float(settings.RAG_SIMILARITY_THRESHOLD or 0.5), 0.55),
        )
        return [
            {
                "id": str(h.id),
                "score": float(h.score),
                "title": (h.payload or {}).get("title", ""),
                "content": (h.payload or {}).get("content", ""),
            }
            for h in hits
        ]
    except Exception:
        return []


def _build_rag_instruction(system_prompt: str, chunks: Optional[List[Dict[str, Any]]]) -> str:
    grounding_rules = (
        "Grounding rules: Use ONLY the provided Knowledge Base Context to answer questions about the company, "
        "products, services, policies, pricing, or uploaded scripts. If the provided Knowledge Base Context does "
        "not contain the answer, clearly state that the information is not available in the knowledge base and "
        "do not invent facts. Never output internal file paths, database IDs, or raw technical metadata."
    )
    if chunks:
        joined = "\n\n".join(f"[{c.get('title', 'Doc')}]: {c.get('content', '')}" for c in chunks)
        context_block = f"\n\nRelevant Knowledge Base Context:\n{joined}\n"
    else:
        context_block = "\n\nRelevant Knowledge Base Context:\n(No matching knowledge base documents found.)\n"
    return f"{system_prompt}\n\n{grounding_rules}{context_block}".strip()


def _format_contents(user_message: str, history: Optional[List[Dict[str, str]]] = None) -> Any:
    if not history:
        return user_message
    formatted: List[types.Content] = []
    for item in history[-10:]:
        role = "model" if item.get("role") == "assistant" else "user"
        text = (item.get("content") or "").strip()
        if text:
            formatted.append(types.Content(role=role, parts=[types.Part.from_text(text=text)]))
    formatted.append(types.Content(role="user", parts=[types.Part.from_text(text=user_message)]))
    return formatted


def generate_gemini_reply(
    *,
    system_prompt: str,
    user_message: str,
    model: Optional[str] = None,
    chunks: Optional[List[Dict[str, Any]]] = None,
    history: Optional[List[Dict[str, str]]] = None,
    temperature: float = 0.4,
    json_mode: bool = False,
) -> Dict[str, Any]:
    start = time.time()
    client = get_genai_client()
    target_model = model or settings.GEMINI_MODEL or "gemini-3.5-flash-lite"

    cfg_kwargs: Dict[str, Any] = {
        "temperature": temperature,
        "system_instruction": _build_rag_instruction(system_prompt, chunks),
    }
    if json_mode:
        cfg_kwargs["response_mime_type"] = "application/json"

    candidates = [m for m in [target_model, "gemini-2.5-flash-lite", "gemini-2.5-flash"] if m]
    contents = _format_contents(user_message, history)

    last_err: Optional[Exception] = None
    resp = None
    used_model = target_model
    for idx, candidate in enumerate(candidates):
        try:
            resp = client.models.generate_content(
                model=candidate,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            used_model = candidate
            break
        except Exception as err:
            last_err = err
            msg = str(err)
            if any(code in msg for code in ("503", "429", "404", "UNAVAILABLE", "NOT_FOUND")):
                if idx == 0:
                    time.sleep(1.0)
                continue
            raise
    if resp is None and last_err is not None:
        raise last_err

    latency_ms = int((time.time() - start) * 1000)
    return {
        "text": (resp.text or "").strip(),
        "model": used_model,
        "latencyMs": latency_ms,
        "chunksRetrieved": len(chunks or []),
    }


def stream_gemini_reply(
    *,
    system_prompt: str,
    user_message: str,
    model: Optional[str] = None,
    chunks: Optional[List[Dict[str, Any]]] = None,
    history: Optional[List[Dict[str, str]]] = None,
    temperature: float = 0.4,
) -> Generator[Tuple[str, Dict[str, Any]], None, None]:
    start = time.time()
    client = get_genai_client()
    target_model = model or settings.GEMINI_MODEL or "gemini-3.5-flash-lite"
    cfg = types.GenerateContentConfig(
        temperature=temperature,
        system_instruction=_build_rag_instruction(system_prompt, chunks),
    )
    contents = _format_contents(user_message, history)
    candidates = [m for m in [target_model, "gemini-2.5-flash-lite", "gemini-2.5-flash"] if m]

    last_err: Optional[Exception] = None
    for candidate in candidates:
        emitted = False
        try:
            for chunk in client.models.generate_content_stream(
                model=candidate,
                contents=contents,
                config=cfg,
            ):
                delta = getattr(chunk, "text", None) or ""
                if delta:
                    emitted = True
                    yield ("token", {"delta": delta})
            yield (
                "done",
                {
                    "modelUsed": candidate,
                    "latencyMs": int((time.time() - start) * 1000),
                    "chunksRetrieved": len(chunks or []),
                    "groundedInKnowledgeBase": bool(chunks),
                    "confidenceScore": round(max((c.get("score", 0.0) for c in (chunks or [])), default=0.0), 3),
                },
            )
            return
        except Exception as err:
            last_err = err
            msg = str(err)
            if not emitted and any(code in msg for code in ("503", "429", "404", "UNAVAILABLE", "NOT_FOUND")):
                continue
            yield ("error", {"message": msg[:300]})
            return
    if last_err is not None:
        yield ("error", {"message": str(last_err)[:300]})
