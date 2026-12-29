"""Regression checks for meteorjson shim replacing vulnerable transitive orjson."""

from __future__ import annotations

import importlib


def test_orjson_import_resolves_to_meteorjson_shim() -> None:
    orjson = importlib.import_module("orjson")
    meteorjson = importlib.import_module("meteorjson")
    assert orjson.dumps is meteorjson.dumps
    assert orjson.loads is meteorjson.loads


def test_nested_array_round_trip() -> None:
    import orjson

    depth = 64
    nested: list = []
    current = nested
    for _ in range(depth):
        current.append([])
        current = current[0]
    current.append(1)
    raw = orjson.dumps(nested)
    assert orjson.loads(raw) == nested


def test_many_object_keys_round_trip() -> None:
    import orjson

    obj = {f"k{i}": i for i in range(256)}
    assert orjson.loads(orjson.dumps(obj)) == obj