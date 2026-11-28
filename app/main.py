"""FastAPI entry point for the two-keyboard MIDI drill."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .engine import EngineError, engine

app = FastAPI(
    title="Two-Keyboard MIDI Transpose Drill API",
    description=(
        "两把 MIDI 键盘共用本地模拟音源：按下时锁定映射音高、同音高引用计数、"
        "指令暂扣/顺序放行、连接代际隔离与重连快照恢复。"
    ),
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(EngineError)
async def engine_error_handler(_: Request, exc: EngineError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "ok": False,
            "error": exc.code,
            "detail": exc.message,
            "details": exc.details,
        },
    )


# ---------------------------------------------------------------------------
# Flexible request models
# ---------------------------------------------------------------------------


class FlexibleBody(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    keyboard: Optional[Any] = None
    keyboard_id: Optional[Any] = Field(default=None, alias="keyboardId")
    kb: Optional[Any] = None
    id: Optional[Any] = None

    note: Optional[Any] = None
    key: Optional[Any] = None
    midi_note: Optional[Any] = Field(default=None, alias="midiNote")
    midi: Optional[Any] = None
    pitch: Optional[Any] = None

    velocity: Optional[int] = Field(default=100, ge=0, le=127)
    transpose: Optional[Any] = None
    semitones: Optional[Any] = None
    shift: Optional[Any] = None
    value: Optional[Any] = None

    connection_id: Optional[str] = Field(default=None, alias="connectionId")
    keep_holding: Optional[bool] = Field(default=None, alias="keepHolding")
    restore: Optional[bool] = True
    effective_only: Optional[bool] = Field(default=None, alias="effectiveOnly")
    all: Optional[bool] = None
    current_connection: Optional[bool] = Field(default=None, alias="currentConnection")


async def payload(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    """Merge query, JSON/form and typed body values.

    The API has a small surface but several plausible naming conventions are
    accepted to make demos and manual calls forgiving.
    """

    data: dict[str, Any] = dict(request.query_params)
    if body is not None:
        dumped = body.model_dump(exclude_unset=True, exclude_none=True, by_alias=False)
        data.update(dumped)
        if body.model_extra:
            data.update({k: v for k, v in body.model_extra.items() if v is not None})

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                data.update(raw)
        except Exception:
            # FastAPI/Pydantic has usually already produced a useful response;
            # raw merge is best-effort for this compatibility layer.
            pass
    elif "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        data.update({k: v for k, v in form.items()})

    # Query values are strings; let the engine parse ints where possible.
    return data


def first(data: dict[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def _transpose_value(data: dict[str, Any]) -> Any:
    value = first(data, "transpose", "semitones", "shift", "value", "offset", "delta", "amount")
    if value is not None:
        return value
    octaves = first(data, "octave", "octaves", "octave_shift", "octaveShift")
    if octaves is None:
        return None
    try:
        return int(octaves) * 12
    except (TypeError, ValueError):
        return octaves


def do_press(data: dict[str, Any], path_keyboard: Any = None) -> dict[str, Any]:
    keyboard = path_keyboard if path_keyboard is not None else first(
        data, "keyboard_id", "keyboardId", "keyboard", "kb", "device", "source", "id"
    )
    note = first(
        data,
        "note",
        "key",
        "key_code",
        "keyCode",
        "note_number",
        "noteNumber",
        "midi_note",
        "midiNote",
        "midi",
        "pitch",
    )
    try:
        velocity = int(first(data, "velocity", "vel", default=100))
        if not 0 <= velocity <= 127:
            raise ValueError
    except (TypeError, ValueError):
        raise EngineError(422, "invalid_velocity", "velocity 必须是 0-127 的整数")
    transpose = _transpose_value(data)
    return engine.press_key(keyboard, note, velocity=velocity, transpose=transpose)


def do_release_key(data: dict[str, Any], path_keyboard: Any = None) -> dict[str, Any]:
    keyboard = path_keyboard if path_keyboard is not None else first(
        data, "keyboard_id", "keyboardId", "keyboard", "kb", "device", "source", "id"
    )
    note = first(
        data,
        "note",
        "key",
        "key_code",
        "keyCode",
        "note_number",
        "noteNumber",
        "midi_note",
        "midiNote",
        "midi",
        "pitch",
    )
    return engine.release_key(keyboard, note)


def do_transpose(data: dict[str, Any], path_keyboard: Any = None) -> dict[str, Any]:
    keyboard = path_keyboard if path_keyboard is not None else first(
        data, "keyboard_id", "keyboardId", "keyboard", "kb", "device", "source", "id"
    )
    semitones = _transpose_value(data)
    return engine.set_transpose(keyboard, semitones)


# ---------------------------------------------------------------------------
# Meta and full state
# ---------------------------------------------------------------------------


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "name": "two-keyboard-midi-drill",
        "ok": True,
        "docs": "/docs",
        "health": "/health",
        "quickstart": {
            "press": "POST /api/keyboards/1/press  {\"note\":60}",
            "release": "POST /api/keyboards/1/release {\"note\":60}",
            "transpose": "PUT /api/keyboards/1/transpose {\"transpose\":2}",
            "hold_next": "POST /api/gate/hold-next",
            "release_gate": "POST /api/gate/release",
            "disconnect": "POST /api/source/disconnect",
            "reconnect": "POST /api/source/reconnect",
            "pitches": "GET /api/source/pitches",
            "commands": "GET /api/source/commands",
            "state": "GET /api/state",
        },
    }


@app.get("/health", tags=["meta"])
def health() -> dict[str, Any]:
    return {"ok": True, "status": "ok", "source_connected": engine.connected}


@app.get("/api/state", tags=["state"])
@app.get("/state", tags=["state"], include_in_schema=False)
def get_state() -> dict[str, Any]:
    return engine.state()


@app.post("/api/reset", tags=["state"])
@app.post("/reset", tags=["state"], include_in_schema=False)
def reset() -> dict[str, Any]:
    return engine.reset()


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------


@app.get("/api/keyboards", tags=["keyboards"])
@app.get("/keyboards", tags=["keyboards"], include_in_schema=False)
def keyboards() -> dict[str, Any]:
    return {"ok": True, "keyboards": engine.list_keyboards()}


@app.get("/api/keyboards/{keyboard_id}", tags=["keyboards"])
@app.get("/keyboards/{keyboard_id}", tags=["keyboards"], include_in_schema=False)
def keyboard_detail(keyboard_id: str) -> dict[str, Any]:
    return engine.get_keyboard(keyboard_id)


@app.put("/api/keyboards/{keyboard_id}/transpose", tags=["keyboards"])
@app.post("/api/keyboards/{keyboard_id}/transpose", tags=["keyboards"])
@app.put("/keyboards/{keyboard_id}/transpose", tags=["keyboards"], include_in_schema=False)
@app.post("/keyboards/{keyboard_id}/transpose", tags=["keyboards"], include_in_schema=False)
async def keyboard_transpose(
    keyboard_id: str,
    request: Request,
    body: Optional[FlexibleBody] = None,
) -> dict[str, Any]:
    data = await payload(request, body)
    return do_transpose(data, keyboard_id)


@app.put("/api/keyboards/{keyboard_id}/transpose/{semitones}", tags=["keyboards"], include_in_schema=False)
@app.post("/api/keyboards/{keyboard_id}/transpose/{semitones}", tags=["keyboards"], include_in_schema=False)
async def keyboard_transpose_path(
    keyboard_id: str,
    semitones: int,
    request: Request,
    body: Optional[FlexibleBody] = None,
) -> dict[str, Any]:
    data = await payload(request, body)
    data.setdefault("transpose", semitones)
    return do_transpose(data, keyboard_id)


@app.post("/api/transpose", tags=["keyboards"])
@app.post("/transpose", tags=["keyboards"], include_in_schema=False)
async def global_transpose(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    return do_transpose(await payload(request, body))


@app.post("/api/keyboards/{keyboard_id}/press", tags=["keyboards"])
@app.post("/keyboards/{keyboard_id}/press", tags=["keyboards"], include_in_schema=False)
async def keyboard_press(
    keyboard_id: str,
    request: Request,
    body: Optional[FlexibleBody] = None,
) -> dict[str, Any]:
    return do_press(await payload(request, body), keyboard_id)


@app.post("/api/press", tags=["keyboards"])
@app.post("/press", tags=["keyboards"], include_in_schema=False)
@app.post("/api/note-on", tags=["keyboards"], include_in_schema=False)
@app.post("/note-on", tags=["keyboards"], include_in_schema=False)
async def global_press(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    return do_press(await payload(request, body))


@app.post("/api/keyboards/{keyboard_id}/release", tags=["keyboards"])
@app.post("/keyboards/{keyboard_id}/release", tags=["keyboards"], include_in_schema=False)
async def keyboard_release(
    keyboard_id: str,
    request: Request,
    body: Optional[FlexibleBody] = None,
) -> dict[str, Any]:
    return do_release_key(await payload(request, body), keyboard_id)


@app.post("/api/key-release", tags=["keyboards"])
@app.post("/key-release", tags=["keyboards"], include_in_schema=False)
@app.post("/api/release-key", tags=["keyboards"], include_in_schema=False)
@app.post("/release-key", tags=["keyboards"], include_in_schema=False)
@app.post("/api/note-off", tags=["keyboards"], include_in_schema=False)
@app.post("/note-off", tags=["keyboards"], include_in_schema=False)
async def global_key_release(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    return do_release_key(await payload(request, body))


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


@app.get("/api/gate", tags=["gate"])
@app.get("/gate", tags=["gate"], include_in_schema=False)
def gate_state() -> dict[str, Any]:
    state = engine.gate_state()
    state["ok"] = True
    return state


@app.post("/api/gate/hold-next", tags=["gate"])
@app.post("/api/hold-next", tags=["gate"])
@app.post("/hold-next", tags=["gate"], include_in_schema=False)
def hold_next() -> dict[str, Any]:
    return {"ok": True, **engine.arm_next()}


@app.post("/api/gate/hold", tags=["gate"])
@app.post("/api/hold", tags=["gate"])
@app.post("/hold", tags=["gate"], include_in_schema=False)
@app.post("/api/pause", tags=["gate"], include_in_schema=False)
async def hold(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    data = await payload(request, body)
    next_value = first(data, "next", "hold_next", "holdNext")
    mode = str(first(data, "mode", "action", default="")).lower()
    wants_next = (
        next_value is True
        or str(next_value).lower() in {"1", "true", "yes", "on", "next"}
        or mode in {"next", "hold-next", "hold_next"}
    )
    result = engine.arm_next() if wants_next else engine.hold()
    return {"ok": True, **result}


@app.post("/api/gate/release", tags=["gate"])
@app.post("/api/release-gate", tags=["gate"])
@app.post("/release-gate", tags=["gate"], include_in_schema=False)
@app.post("/api/resume", tags=["gate"], include_in_schema=False)
@app.post("/resume", tags=["gate"], include_in_schema=False)
@app.post("/api/flush", tags=["gate"], include_in_schema=False)
@app.post("/flush", tags=["gate"], include_in_schema=False)
async def gate_release(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    data = await payload(request, body)
    connection_id = first(data, "connection_id", "connectionId", "connection")
    keep_holding = first(data, "keep_holding", "keepHolding")
    limit = first(data, "limit", "count", "max", "batch")
    one = first(data, "one", "next_one", "nextOne", "step")
    if one is True or str(one).lower() in {"1", "true", "yes", "on"}:
        limit = 1
    return engine.release_gate(
        connection_id=connection_id,
        keep_holding=keep_holding,
        limit=limit,
    )


@app.post("/api/gate/release-next", tags=["gate"], include_in_schema=False)
@app.post("/api/release-next", tags=["gate"], include_in_schema=False)
@app.post("/release-next", tags=["gate"], include_in_schema=False)
def release_next() -> dict[str, Any]:
    return engine.release_gate(limit=1)


def _looks_like_key_release(data: dict[str, Any]) -> bool:
    has_keyboard = first(
        data, "keyboard_id", "keyboardId", "keyboard", "kb", "device", "source"
    ) is not None
    has_note = first(
        data,
        "note",
        "key",
        "key_code",
        "keyCode",
        "note_number",
        "noteNumber",
        "midi_note",
        "midiNote",
        "midi",
    ) is not None
    return has_keyboard and has_note


@app.post("/api/release", tags=["compatibility"])
@app.post("/release", tags=["compatibility"], include_in_schema=False)
async def smart_release(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    """Release a key when given keyboard+note, otherwise release the gate."""

    data = await payload(request, body)
    if _looks_like_key_release(data):
        return do_release_key(data)
    connection_id = first(data, "connection_id", "connectionId", "connection")
    keep_holding = first(data, "keep_holding", "keepHolding")
    limit = first(data, "limit", "count", "max", "batch")
    one = first(data, "one", "next_one", "nextOne", "step")
    if one is True or str(one).lower() in {"1", "true", "yes", "on"}:
        limit = 1
    return engine.release_gate(
        connection_id=connection_id,
        keep_holding=keep_holding,
        limit=limit,
    )


# ---------------------------------------------------------------------------
# Simulated source / connection
# ---------------------------------------------------------------------------


@app.get("/api/source", tags=["source"])
@app.get("/source", tags=["source"], include_in_schema=False)
@app.get("/api/synth", tags=["source"], include_in_schema=False)
@app.get("/synth", tags=["source"], include_in_schema=False)
def source() -> dict[str, Any]:
    return {"ok": True, **engine.source_state()}


@app.post("/api/source/disconnect", tags=["source"])
@app.post("/source/disconnect", tags=["source"], include_in_schema=False)
@app.post("/api/synth/disconnect", tags=["source"], include_in_schema=False)
@app.post("/disconnect", tags=["source"], include_in_schema=False)
def disconnect() -> dict[str, Any]:
    return {"ok": True, **engine.disconnect()}


@app.post("/api/source/reconnect", tags=["source"])
@app.post("/source/reconnect", tags=["source"], include_in_schema=False)
@app.post("/api/synth/reconnect", tags=["source"], include_in_schema=False)
@app.post("/reconnect", tags=["source"], include_in_schema=False)
@app.post("/connect", tags=["source"], include_in_schema=False)
async def reconnect(request: Request, body: Optional[FlexibleBody] = None) -> dict[str, Any]:
    data = await payload(request, body)
    restore_value = first(data, "restore", "snapshot", default=True)
    if isinstance(restore_value, str):
        restore = restore_value.lower() not in {"0", "false", "no", "off"}
    else:
        restore = bool(restore_value)
    return engine.reconnect(restore=restore)


@app.get("/api/source/pitches", tags=["source"])
@app.get("/source/pitches", tags=["source"], include_in_schema=False)
@app.get("/api/synth/pitches", tags=["source"], include_in_schema=False)
@app.get("/synth/pitches", tags=["source"], include_in_schema=False)
@app.get("/api/pitches", tags=["source"], include_in_schema=False)
@app.get("/pitches", tags=["source"], include_in_schema=False)
@app.get("/api/active-notes", tags=["source"], include_in_schema=False)
def pitches() -> dict[str, Any]:
    return engine.pitches()


@app.get("/api/source/notes", tags=["source"])
@app.get("/source/notes", tags=["source"], include_in_schema=False)
@app.get("/api/sounding-notes", tags=["source"], include_in_schema=False)
def sounding_notes() -> dict[str, Any]:
    state = engine.pitches()
    state["notes"] = state["pitches"]
    return state


@app.get("/api/source/commands", tags=["source"])
@app.get("/source/commands", tags=["source"], include_in_schema=False)
@app.get("/api/synth/commands", tags=["source"], include_in_schema=False)
@app.get("/api/effective-commands", tags=["source"], include_in_schema=False)
@app.get("/api/commands", tags=["source"], include_in_schema=False)
@app.get("/commands", tags=["source"], include_in_schema=False)
@app.get("/api/history", tags=["source"], include_in_schema=False)
@app.get("/history", tags=["source"], include_in_schema=False)
async def commands(request: Request) -> dict[str, Any]:
    q = request.query_params
    all_flag = q.get("all") in {"1", "true", "yes", "on"}
    effective_only = not all_flag and q.get("effective_only", "true").lower() not in {"0", "false", "no", "off"}
    current_connection = q.get("current_connection", q.get("currentConnection", "")).lower() in {"1", "true", "yes", "on"}
    connection_id = q.get("connection_id") or q.get("connectionId")
    return engine.list_commands(
        effective_only=effective_only,
        connection_id=connection_id,
        current_connection=current_connection,
    )


@app.get("/api/source/history", tags=["source"], include_in_schema=False)
async def source_history(request: Request) -> dict[str, Any]:
    q = request.query_params
    all_flag = q.get("all") in {"1", "true", "yes", "on"}
    effective_only = not all_flag and q.get("effective_only", "true").lower() not in {"0", "false", "no", "off"}
    current_connection = q.get("current_connection", q.get("currentConnection", "")).lower() in {"1", "true", "yes", "on"}
    connection_id = q.get("connection_id") or q.get("connectionId")
    return engine.list_commands(
        effective_only=effective_only,
        connection_id=connection_id,
        current_connection=current_connection,
    )


@app.get("/api/events", tags=["state"])
@app.get("/events", tags=["state"], include_in_schema=False)
def events() -> dict[str, Any]:
    return engine.list_events()
