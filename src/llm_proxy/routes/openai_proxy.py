"""OpenAI-compatible pass-through route, bounded queue, and SSE stream accumulator."""

import codecs
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, StreamingResponse

from llm_proxy.dispatch import NodeQueue, acquire_and_prepare_upstream, get_node_queue
from llm_proxy.models import (
    InstanceNotFoundError,
    ModelNotFoundError,
    NodeBootTimeoutError,
    NodeNotFoundError,
    NoNodesConfiguredError,
    QueueFullError,
    SecretDecryptionError,
    is_filesystem_model_path,
    public_error_message,
    sanitize_error_text,
    sanitize_model_name,
    validate_proxy_subpath,
)
from llm_proxy.routes.nodes import require_api_key
from llm_proxy.upstream import parse_sse_data_line

logger = logging.getLogger(__name__)

__all__ = [
    "NodeQueue",
    "SSEStreamAccumulator",
    "get_node_queue",
    "proxy_openai",
    "router",
]

router = APIRouter(tags=["openai-proxy"])

_STRIPPED_UPSTREAM_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "content-length",
        "connection",
        "keep-alive",
        "transfer-encoding",
        "cookie",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "upgrade",
        "forwarded",
        "x-llm-node",
        "x-llm-instance",
        "x-real-ip",
    }
)
_STRIPPED_UPSTREAM_PREFIXES = ("x-auth-", "x-forwarded-")


def _filter_upstream_headers(headers: Any) -> dict[str, str]:
    """Strip hop-by-hop, routing, proxy-identity, and client auth headers before forwarding."""
    dynamic_hop: set[str] = set()
    raw_conn_values = (
        headers.getlist("connection")
        if hasattr(headers, "getlist")
        else ([headers["connection"]] if "connection" in headers else [])
    )
    for raw_conn in raw_conn_values:
        for token in str(raw_conn).split(","):
            cleaned = token.strip().lower()
            if cleaned:
                dynamic_hop.add(cleaned)

    filtered: dict[str, str] = {}
    for key, value in headers.items():
        lowered = str(key).lower()
        if (
            lowered in _STRIPPED_UPSTREAM_HEADERS
            or lowered in dynamic_hop
            or lowered.startswith(_STRIPPED_UPSTREAM_PREFIXES)
        ):
            continue
        filtered[str(key)] = str(value)
    return filtered


def _sanitize_openai_response_json(
    req_path: str,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Strip local filesystem paths from OpenAI/llama.cpp JSON payloads."""
    changed = False
    if req_path.rstrip("/") == "/v1/models":
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                for key in ("id", "root"):
                    val = item.get(key)
                    if isinstance(val, str):
                        clean_val = sanitize_model_name(val)
                        if clean_val != val:
                            item[key] = clean_val
                            changed = True
                meta = item.get("meta")
                if isinstance(meta, dict):
                    for mk in list(meta.keys()):
                        mv = meta[mk]
                        if mk in ("path", "fname", "file"):
                            del meta[mk]
                            changed = True
                        elif isinstance(mv, str) and is_filesystem_model_path(mv):
                            meta[mk] = sanitize_model_name(mv)
                            changed = True

        extra_models = payload.get("models")
        if isinstance(extra_models, list):
            for entry in extra_models:
                if not isinstance(entry, dict):
                    continue
                for dk in ("path", "fname", "file"):
                    if dk in entry:
                        del entry[dk]
                        changed = True
                for key, val in list(entry.items()):
                    if key in ("name", "model", "id") and isinstance(val, str):
                        clean_val = sanitize_model_name(val)
                        if clean_val != val:
                            entry[key] = clean_val
                            changed = True
                    elif isinstance(val, str) and is_filesystem_model_path(val):
                        entry[key] = sanitize_model_name(val)
                        changed = True

    top_model = payload.get("model")
    if isinstance(top_model, str):
        clean_top = sanitize_model_name(top_model)
        if clean_top != top_model:
            payload["model"] = clean_top
            changed = True

    return payload, changed


def _process_and_sanitize_sse_line(
    line: str,
) -> tuple[bytes, dict[str, Any] | None]:
    """Parse an SSE line once, scrub local paths in `model`, and return (encoded_bytes, event)."""
    stripped = line.rstrip("\r\n")
    ending = line[len(stripped) :]
    line_bytes = line.encode("utf-8")
    if not stripped.startswith("data:"):
        return line_bytes, None
    payload_str = stripped[5:].strip()
    if not payload_str or payload_str == "[DONE]":
        return line_bytes, None
    try:
        obj = json.loads(payload_str)
    except json.JSONDecodeError:
        return line_bytes, None
    if not isinstance(obj, dict):
        return line_bytes, None
    model_val = obj.get("model")
    if isinstance(model_val, str):
        clean_model = sanitize_model_name(model_val)
        if clean_model != model_val:
            obj["model"] = clean_model
            line_bytes = f"data: {json.dumps(obj)}{ending}".encode()
    return line_bytes, obj


def _sanitize_sse_line(line: str) -> str:
    """Sanitize the top-level JSON model field inside an SSE data line if needed."""
    out_bytes, _evt = _process_and_sanitize_sse_line(line)
    return out_bytes.decode("utf-8")


class SSEStreamAccumulator:
    """Reassembles streamed OpenAI SSE deltas into text and structured response JSON."""

    def __init__(self, max_bytes: int = 2 * 1024 * 1024) -> None:
        self.max_bytes = max_bytes
        self.truncated = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._line_buffer = ""
        self._text_parts: list[str] = []
        self._captured_bytes = 0
        self._tool_calls: dict[int, dict[str, Any]] = {}
        self._finish_reason: str | None = None
        self._usage: dict[str, Any] | None = None
        self._timings: dict[str, Any] | None = None

    def _append_text(self, piece: str) -> None:
        if not piece or self.truncated:
            return
        encoded = piece.encode("utf-8")
        remaining = self.max_bytes - self._captured_bytes
        if remaining <= 0:
            self.truncated = True
            return
        if len(encoded) > remaining:
            clipped = encoded[:remaining].decode("utf-8", errors="ignore")
            self._text_parts.append(clipped)
            self._captured_bytes += len(clipped.encode("utf-8"))
            self.truncated = True
            return
        self._text_parts.append(piece)
        self._captured_bytes += len(encoded)

    def _process_line(self, raw_line: str) -> None:
        event = parse_sse_data_line(raw_line)
        if event is not None:
            self.feed_event(event)

    def feed_event(self, event: dict[str, Any]) -> None:
        """Accumulate an already-parsed OpenAI SSE JSON event dictionary."""
        if isinstance(event.get("usage"), dict):
            self._usage = event["usage"]
        if isinstance(event.get("timings"), dict):
            self._timings = event["timings"]

        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        choice = choices[0]
        if not isinstance(choice, dict):
            return

        if choice.get("finish_reason") is not None:
            self._finish_reason = str(choice["finish_reason"])

        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return

        content = delta.get("content")
        if isinstance(content, str):
            self._append_text(content)

        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index", 0))
                entry = self._tool_calls.setdefault(
                    idx,
                    {
                        "index": idx,
                        "id": None,
                        "type": None,
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tc.get("id") is not None:
                    entry["id"] = tc["id"]
                if tc.get("type") is not None:
                    entry["type"] = tc["type"]
                fn = tc.get("function")
                if isinstance(fn, dict):
                    if isinstance(fn.get("name"), str):
                        entry["function"]["name"] += fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        entry["function"]["arguments"] += fn["arguments"]

    def feed(self, chunk: bytes) -> None:
        """Consume a raw byte chunk from the upstream SSE stream."""
        text = self._decoder.decode(chunk, final=False)
        self._line_buffer += text
        while "\n" in self._line_buffer:
            line, self._line_buffer = self._line_buffer.split("\n", 1)
            self._process_line(line)

    def finalize(self) -> tuple[str, dict[str, Any]]:
        """Return (assembled_text, response_json) accumulated from SSE events."""
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._line_buffer += tail
        if self._line_buffer:
            self._process_line(self._line_buffer)
            self._line_buffer = ""

        assembled_text = "".join(self._text_parts)
        ordered_tools = [self._tool_calls[idx] for idx in sorted(self._tool_calls)]
        summary: dict[str, Any] = {
            "content": assembled_text,
            "finish_reason": self._finish_reason,
            "usage": self._usage,
            "timings": self._timings,
            "tool_calls": ordered_tools,
            "truncated": self.truncated,
        }
        return assembled_text, summary


@router.api_route(
    "/v1/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    dependencies=[Depends(require_api_key)],
)
async def proxy_openai(path: str, request: Request) -> Response:
    """Forward OpenAI-compatible requests to the active GPU node."""
    node_selector = request.app.state.node_selector
    power_manager = request.app.state.power_manager
    db = request.app.state.db
    http_client: httpx.AsyncClient = request.app.state.http_client
    settings = request.app.state.settings

    raw_path_bytes = request.scope.get("raw_path")
    raw_path_str = (
        raw_path_bytes.decode("latin-1")
        if isinstance(raw_path_bytes, (bytes, bytearray))
        else ""
    )
    try:
        clean_subpath = validate_proxy_subpath(path)
        if raw_path_str:
            validate_proxy_subpath(raw_path_str, require_v1_prefix=True)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    body_bytes = await request.body()
    request_json: dict[str, Any] = {}
    raw_model = ""
    clean_model = ""
    stream = False
    if body_bytes:
        try:
            parsed = json.loads(body_bytes)
            if isinstance(parsed, dict):
                request_json = parsed
                raw_model = str(parsed.get("model", ""))
                clean_model = sanitize_model_name(raw_model)
                stream = bool(parsed.get("stream", False))
        except json.JSONDecodeError:
            request_json = {}

    requested_node = request.headers.get("x-llm-node")
    requested_instance = request.headers.get("x-llm-instance")

    if (
        request.method == "GET"
        and clean_subpath.rstrip("/") == "models"
        and not requested_node
        and not requested_instance
    ):
        enabled_instances = [i for i in await db.list_instances() if i.enabled]
        if enabled_instances:
            seen_models: dict[str, str] = {}
            for inst in enabled_instances:
                for raw_m in dict.fromkeys([inst.model_name, *inst.models]):
                    clean_m = sanitize_model_name(raw_m)
                    if clean_m and clean_m not in seen_models:
                        seen_models[clean_m] = inst.node_name
            return JSONResponse(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": model_id,
                            "object": "model",
                            "owned_by": owner_node,
                        }
                        for model_id, owner_node in seen_models.items()
                    ],
                }
            )

    try:
        node, instance = await node_selector.select_target(
            requested_node=requested_node,
            requested_instance=requested_instance,
            model=clean_model or None,
        )
    except NoNodesConfiguredError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except (NodeNotFoundError, InstanceNotFoundError, ModelNotFoundError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    req_path = f"/v1/{clean_subpath}"
    stack = AsyncExitStack()
    try:
        try:
            prepared = await acquire_and_prepare_upstream(
                stack,
                db=db,
                power_manager=power_manager,
                node=node,
                instance=instance,
                path=req_path,
                model=raw_model,
                query=request.url.query,
                lease_owner="proxy",
                app_state=request.app.state,
                use_memory_queue=True,
            )
        except QueueFullError:
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": "5"},
                content={
                    "error": {"message": "Queue full", "type": "rate_limit_error"}
                },
            )
        except NodeBootTimeoutError as exc:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc)
            ) from exc
        except SecretDecryptionError as exc:
            logger.error("Credential decryption failed during proxy dispatch: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=public_error_message(exc),
            ) from exc

        target = prepared.target
        logged_request_json = (
            {**request_json, "model": clean_model}
            if "model" in request_json
            else request_json
        )
        req_record = await db.create_request(
            node_name=node.node_name,
            instance_name=instance.instance_name if instance else "",
            path=req_path,
            model=clean_model,
            stream=stream,
            status="running",
            request_json=(
                logged_request_json
                if settings.request_log_store_content
                else {"redacted": True}
            ),
        )

        outbound_body_bytes = body_bytes
        if (
            instance is not None
            and clean_model
            and "model" in request_json
            and target.upstream_model
            and target.upstream_model != raw_model
        ):
            outbound_body_bytes = json.dumps(
                {**request_json, "model": target.upstream_model}
            ).encode("utf-8")

        target_url = target.target_url

        fwd_headers = _filter_upstream_headers(request.headers)
        if target.auth_header:
            fwd_headers["Authorization"] = target.auth_header

        if stream:
            stream_cm = http_client.stream(
                request.method,
                target_url,
                headers=fwd_headers,
                content=outbound_body_bytes,
            )
            try:
                upstream_resp = await stream_cm.__aenter__()
            except httpx.TimeoutException as exc:
                sc = getattr(request.app.state, "status_cache", None)
                if sc is not None and hasattr(sc, "invalidate"):
                    sc.invalidate(node.node_name)
                logger.warning(
                    "Upstream timeout for stream request %s: %s", req_record.id, exc
                )
                await db.complete_request(
                    req_record.id, status="timeout", error=str(exc)
                )
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail=f"Upstream request timed out (request #{req_record.id})",
                ) from exc
            except httpx.HTTPError as exc:
                sc = getattr(request.app.state, "status_cache", None)
                if sc is not None and hasattr(sc, "invalidate"):
                    sc.invalidate(node.node_name)
                logger.warning(
                    "Upstream error for stream request %s: %s", req_record.id, exc
                )
                await db.complete_request(
                    req_record.id, status="failed", error=str(exc)
                )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Upstream service unavailable (request #{req_record.id})",
                ) from exc

            accumulator = SSEStreamAccumulator(
                max_bytes=settings.stream_capture_max_bytes
            )

            async def _stream_body() -> AsyncIterator[bytes]:
                final_status = (
                    "completed" if 200 <= upstream_resp.status_code < 400 else "failed"
                )
                error_msg: str | None = None
                stream_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                line_buf = ""
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        line_buf += stream_decoder.decode(chunk, final=False)
                        while "\n" in line_buf:
                            raw_line, line_buf = line_buf.split("\n", 1)
                            out_bytes, evt = _process_and_sanitize_sse_line(
                                f"{raw_line}\n"
                            )
                            if evt is not None:
                                accumulator.feed_event(evt)
                            yield out_bytes
                    tail = stream_decoder.decode(b"", final=True)
                    if tail:
                        line_buf += tail
                    if line_buf:
                        out_bytes, evt = _process_and_sanitize_sse_line(line_buf)
                        if evt is not None:
                            accumulator.feed_event(evt)
                        yield out_bytes
                except BaseException as exc:
                    final_status = "failed"
                    error_msg = sanitize_error_text(str(exc)) or type(exc).__name__
                    raise
                finally:
                    with contextlib.suppress(Exception):
                        await stream_cm.__aexit__(None, None, None)
                    assembled_text, summary_json = accumulator.finalize()
                    await db.complete_request(
                        req_record.id,
                        status=final_status,
                        response_json=(
                            summary_json if settings.request_log_store_content else None
                        ),
                        assembled_text=(
                            assembled_text
                            if settings.request_log_store_content
                            else None
                        ),
                        error=error_msg,
                    )
                    await stack.aclose()

            media_type = upstream_resp.headers.get("content-type", "text/event-stream")
            return StreamingResponse(
                _stream_body(),
                status_code=upstream_resp.status_code,
                media_type=media_type,
            )

        try:
            upstream_resp = await http_client.request(
                request.method,
                target_url,
                headers=fwd_headers,
                content=outbound_body_bytes,
            )
        except httpx.TimeoutException as exc:
            sc = getattr(request.app.state, "status_cache", None)
            if sc is not None and hasattr(sc, "invalidate"):
                sc.invalidate(node.node_name)
            logger.warning("Upstream timeout for request %s: %s", req_record.id, exc)
            await db.complete_request(req_record.id, status="timeout", error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=f"Upstream request timed out (request #{req_record.id})",
            ) from exc
        except httpx.HTTPError as exc:
            sc = getattr(request.app.state, "status_cache", None)
            if sc is not None and hasattr(sc, "invalidate"):
                sc.invalidate(node.node_name)
            logger.warning("Upstream error for request %s: %s", req_record.id, exc)
            await db.complete_request(req_record.id, status="failed", error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Upstream service unavailable (request #{req_record.id})",
            ) from exc

        resp_json: dict[str, Any] | None = None
        out_content = upstream_resp.content
        if upstream_resp.content:
            with contextlib.suppress(json.JSONDecodeError):
                parsed_resp = upstream_resp.json()
                if isinstance(parsed_resp, dict):
                    resp_json, changed = _sanitize_openai_response_json(
                        req_path, parsed_resp
                    )
                    if changed:
                        out_content = json.dumps(resp_json).encode("utf-8")

        final_status = (
            "completed" if 200 <= upstream_resp.status_code < 400 else "failed"
        )
        error_text = (
            None
            if final_status == "completed"
            else sanitize_error_text(upstream_resp.text[:1000])
        )
        await db.complete_request(
            req_record.id,
            status=final_status,
            response_json=resp_json if settings.request_log_store_content else None,
            error=error_text,
        )
        await stack.aclose()
        return Response(
            content=out_content,
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type"),
        )
    except BaseException:
        await stack.aclose()
        raise
