from hashlib import sha256

import orjson


def hash_payload(value: object) -> str:
    """SHA-256 of sorted-key JSON; values orjson cannot encode are hashed as str()."""
    return sha256(orjson.dumps(value, option=orjson.OPT_SORT_KEYS, default=str)).hexdigest()
