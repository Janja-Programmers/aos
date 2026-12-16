"""Marketplace proximity filtering against explicitly published Seller locations."""
from __future__ import annotations

from aos.services.ads.errors import AdsValidationError
from aos.services.maps.errors import MapsError
from aos.services.maps.spatial import radius_bbox, seller_distance_sql
from aos.services.maps.validation import validate_coordinate, validate_latitude, validate_longitude

DEFAULT_RADIUS_KM = 10
MIN_RADIUS_KM = 0.1
MAX_RADIUS_KM = 100
NEARBY_IP_LIMIT = 60


def normalize_nearby(payload):
    fields = ("latitude", "longitude", "radius_km")
    if not any(k in payload for k in fields):
        return None
    try:
        lat = validate_latitude(payload.get("latitude"))
        lon = validate_longitude(payload.get("longitude"))
        radius = validate_coordinate(value=payload.get("radius_km", DEFAULT_RADIUS_KM),
                                     label="radius_km", minimum=MIN_RADIUS_KM, maximum=MAX_RADIUS_KM)
    except MapsError:
        raise AdsValidationError("Invalid nearby coordinates or radius.", code="INVALID_AD_INPUT") from None
    return {"latitude": lat, "longitude": lon, "radius_km": radius}


def nearby_sql(nearby):
    """All coordinates are bound SQL values. Seller visibility is still Ads-owned."""
    box = radius_bbox(**nearby)
    values = {"near_lat": nearby["latitude"], "near_lon": nearby["longitude"], "near_radius": nearby["radius_km"],
              **{"near_"+key: box[key] for key in ("south", "north", "west", "east")}}
    expression = seller_distance_sql(latitude_parameter="%(near_lat)s", longitude_parameter="%(near_lon)s")
    conditions = [
        "s.has_location = 1",
        "s.public_id REGEXP '^SELLER-[A-Z2-7]{20}
        "s.country_code REGEXP '^[A-Za-z]{2}$'",
        "s.latitude BETWEEN %(near_south)s AND %(near_north)s",
        "s.longitude BETWEEN -180 AND 180",
        "(s.longitude >= %(near_west)s OR s.longitude <= %(near_east)s)" if box["crosses_antimeridian"]
        else "s.longitude BETWEEN %(near_west)s AND %(near_east)s",
        f"{expression} <= %(near_radius)s",
    ]
    return conditions, values, expression


def nearby_metadata(nearby):
    return {"radius_km": nearby["radius_km"], "distance_basis": "seller_public_location",
            "distance_method": "great_circle", "sort": "nearest"}
",
        "s.country_code REGEXP '^[A-Za-z]{2}$'",
        "s.latitude BETWEEN %(near_south)s AND %(near_north)s",
        "s.longitude BETWEEN -180 AND 180",
        "(s.longitude >= %(near_west)s OR s.longitude <= %(near_east)s)" if box["crosses_antimeridian"]
        else "s.longitude BETWEEN %(near_west)s AND %(near_east)s",
        f"{expression} <= %(near_radius)s",
    ]
    return conditions, values, expression


def nearby_metadata(nearby):
    return {"radius_km": nearby["radius_km"], "distance_basis": "seller_public_location",
            "distance_method": "great_circle", "sort": "nearest"}
