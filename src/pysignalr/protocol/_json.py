"""JSON helpers for raw messages and SignalR handshakes."""

from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import fields
from dataclasses import is_dataclass
from enum import Enum
from typing import Any
from uuid import UUID


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise json.JSONDecodeError('Invalid JSON number', token, 0)
    return value


def loads(data: str | bytes) -> Any:
    if isinstance(data, bytes):
        data = data.decode('utf-8')
    return json.loads(data, parse_constant=_finite_float, parse_float=_finite_float)


def _prepare(value: Any) -> Any:
    # JSONEncoder.default never sees native floats, including those in nested containers.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (dt.date, dt.time)):
        if isinstance(value, dt.time) and value.tzinfo is not None:
            raise TypeError('datetime.time must not have tzinfo set')
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return _prepare(value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _prepare(getattr(value, f.name)) for f in fields(value) if not f.name.startswith('_')}
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError('Dict key must be str')
        return {key: _prepare(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_prepare(item) for item in value]
    if isinstance(value, int) and not -(2**63) <= value < 2**64:
        raise TypeError('Integer exceeds 64-bit range')
    return value


def dumps(data: dict[str, Any]) -> bytes:
    return json.dumps(_prepare(data), ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
