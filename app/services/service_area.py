"""Outer Bengaluru bounds, matching SERVICE_AREA.bounds in 3PL.

The rectangle rules out distant pins independently of the parcel's PIN code.
3PL still applies its more precise serviceable PIN code list.
"""

SOUTH, NORTH = 12.55, 13.35
WEST, EAST = 77.25, 77.95

PLACES_RECTANGLE = {
    "low": {"latitude": SOUTH, "longitude": WEST},
    "high": {"latitude": NORTH, "longitude": EAST},
}


def local_coordinates(latitude, longitude):
    return (isinstance(latitude, (float, int)) and isinstance(longitude, (float, int))
            and SOUTH <= latitude <= NORTH and WEST <= longitude <= EAST)


def local_pin(point):
    return isinstance(point, dict) and local_coordinates(point.get("latitude"), point.get("longitude"))
