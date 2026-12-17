from __future__ import annotations

import hashlib
import json
import unicodedata

ENTITY_TYPES = ("person", "place", "organization", "item", "other")
RELATION_TYPE = "related"
RULE_VERSION = "retrieval-v3"
PARSER_VERSION = "1"


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ontology_payload() -> dict:
    return {
        "entity_types": list(ENTITY_TYPES),
        "relation_types": [{"type": RELATION_TYPE, "label": "相关", "symmetric": True}],
    }
