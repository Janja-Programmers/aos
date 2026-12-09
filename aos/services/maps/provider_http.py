"""Bound decoded geocoding responses before JSON parsing."""
import json

MAX_GEOCODER_BYTES = 2 * 1024 * 1024


def read_json(response, error_type):
    body = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if len(body) + len(chunk) > MAX_GEOCODER_BYTES:
            raise error_type("The geocoding response exceeded its size limit.")
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise error_type("The geocoding service returned an invalid response.") from exc
