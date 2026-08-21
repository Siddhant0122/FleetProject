"""KML parsing.

Uploaded files are untrusted input, and XML is a famously hostile format.  The
specific attacks this guards against, and how:

* **XXE / external entity expansion** — ``<!ENTITY x SYSTEM "file:///etc/passwd">``
  turns a route upload into arbitrary file read, or into SSRF against internal
  endpoints.  Mitigated by ``defusedxml``, which refuses DTDs and entity
  declarations outright.  ``xml.etree.ElementTree`` is safer than it used to be
  but still expands internal entities, so it is not used here.
* **Billion laughs / quadratic blowup** — a 2 KB file that expands to gigabytes
  of memory.  Also blocked by ``defusedxml``.
* **Decompression and size** — the byte cap is enforced by the caller *before*
  parsing (``ROUTE_UPLOAD_MAX_BYTES``), because a parser that reads first and
  checks the size after has already lost.
* **Resource exhaustion via legitimate-looking input** — a valid KML with ten
  million coordinates.  Capped by ``ROUTE_MAX_POINTS``, and the cap is a hard
  rejection rather than a silent truncation: quietly keeping the first 20 000
  points would give the customer a route that is not the one they uploaded, and
  deviation alerts they cannot explain.

Format scope: ``LineString`` and ``gx:Track`` coordinates from any number of
Placemarks.  Multiple placemarks are concatenated in document order, with a
warning, because a route exported as several segments is the common real-world
case and failing it would be unhelpful.  Polygons are rejected — an area is not
a route, and treating a polygon's boundary as one would produce nonsense
deviation distances.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

from app.core.exceptions import InvalidRouteError
from app.core.logging import get_logger
from app.domain.routes.geometry import (
    Coordinate,
    InvalidCoordinateError,
    RouteGeometry,
    validate_coordinate,
)

logger = get_logger(__name__)

_KML_NS = {
    "kml": "http://www.opengis.net/kml/2.2",
    "kml21": "http://earth.google.com/kml/2.1",
    "kml20": "http://earth.google.com/kml/2.0",
    "gx": "http://www.google.com/kml/ext/2.2",
}

#: KML coordinate tuples are ``lon,lat[,alt]`` separated by whitespace.
_COORD_SPLIT = re.compile(r"[\s\n\r\t]+")


@dataclass(slots=True)
class ParsedRoute:
    geometry: RouteGeometry
    warnings: list[str] = field(default_factory=list)


def _local_name(tag: str) -> str:
    """Strip the namespace.

    KML in the wild uses at least four namespace URIs (2.0, 2.1, 2.2, and the
    Google extension), plus files with no namespace at all from tools that emit
    it incorrectly.  Matching on local names accepts all of them instead of
    failing on a technicality that the user cannot fix.
    """
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_coordinate_text(raw: str, warnings: list[str]) -> list[Coordinate]:
    points: list[Coordinate] = []
    skipped = 0
    for token in _COORD_SPLIT.split(raw.strip()):
        if not token:
            continue
        parts = token.split(",")
        if len(parts) < 2:
            skipped += 1
            continue
        try:
            lon, lat = float(parts[0]), float(parts[1])
            points.append(validate_coordinate(lon, lat))
        except (ValueError, InvalidCoordinateError):
            skipped += 1
            continue
    if skipped:
        warnings.append(
            f"{skipped} coordinate token(s) were unparseable or out of range and "
            "were ignored"
        )
    return points


def _parse_gx_track(element, warnings: list[str]) -> list[Coordinate]:  # noqa: ANN001
    """``gx:Track`` stores each position in its own ``<gx:coord>`` as ``lon lat alt``."""
    points: list[Coordinate] = []
    for child in element.iter():
        if _local_name(child.tag) != "coord" or not (child.text or "").strip():
            continue
        parts = (child.text or "").split()
        if len(parts) < 2:
            continue
        try:
            points.append(validate_coordinate(float(parts[0]), float(parts[1])))
        except (ValueError, InvalidCoordinateError):
            continue
    if points:
        warnings.append("route was read from a gx:Track; timestamps were ignored")
    return points


def parse_kml(content: bytes, *, max_points: int) -> ParsedRoute:
    """Parse KML bytes into a validated ``RouteGeometry``.

    Raises ``InvalidRouteError`` (HTTP 422) with a message that tells the user
    what to fix — "no LineString found" is actionable, "parse error" is not.
    """
    if not content.strip():
        raise InvalidRouteError("The uploaded file is empty.")

    try:
        root = DefusedET.fromstring(
            content,
            # defusedxml defaults to forbid_entities=True and
            # forbid_external=True but leaves forbid_dtd=False, so a bare
            # <!DOCTYPE ... SYSTEM "http://attacker/evil.dtd"> parses without
            # complaint (it simply is not fetched).  A KML export never needs a
            # DTD, so forbidding it outright removes the whole class of
            # entity-expansion tricks instead of relying on each individual
            # guard.
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        )
    except DefusedXmlException as exc:
        # An explicit XXE/DTD rejection.  Logged at WARNING because it is a
        # signal worth seeing — benign exports do not contain entity
        # declarations.
        logger.warning("rejected KML with unsafe XML constructs", extra={"error": str(exc)})
        raise InvalidRouteError(
            "The file contains XML constructs that are not allowed "
            "(document type definitions or entities). Export a plain KML."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - any parse failure is user error
        raise InvalidRouteError(
            "The file is not valid XML/KML and could not be parsed."
        ) from exc

    if _local_name(root.tag) not in {"kml", "Document", "Folder"}:
        raise InvalidRouteError(
            f"Expected a KML document; found root element <{_local_name(root.tag)}>."
        )

    warnings: list[str] = []
    segments: list[list[Coordinate]] = []
    saw_polygon = False

    for element in root.iter():
        name = _local_name(element.tag)

        if name == "Polygon":
            saw_polygon = True
            continue

        if name == "LineString":
            for child in element:
                if _local_name(child.tag) == "coordinates" and (child.text or "").strip():
                    points = _parse_coordinate_text(child.text or "", warnings)
                    if points:
                        segments.append(points)

        elif name == "Track":  # gx:Track
            points = _parse_gx_track(element, warnings)
            if points:
                segments.append(points)

    if not segments:
        if saw_polygon:
            raise InvalidRouteError(
                "The file contains only Polygon geometry. A planned route must "
                "be a LineString (a path), not an area."
            )
        raise InvalidRouteError(
            "No route geometry found. The KML must contain at least one "
            "LineString or gx:Track with coordinates."
        )

    if saw_polygon:
        warnings.append("Polygon geometry in the file was ignored")
    if len(segments) > 1:
        warnings.append(
            f"{len(segments)} path segments were joined in document order; "
            "verify the resulting route is continuous"
        )

    flattened: list[Coordinate] = [point for segment in segments for point in segment]

    # Hard rejection, not truncation — see the module docstring.
    if len(flattened) > max_points:
        raise InvalidRouteError(
            f"The route has {len(flattened)} points, which exceeds the limit of "
            f"{max_points}. Simplify the route before uploading."
        )

    try:
        geometry = RouteGeometry.from_points(flattened)
    except ValueError as exc:
        raise InvalidRouteError(
            "The route must contain at least two distinct coordinates."
        ) from exc

    collapsed = len(flattened) - len(geometry.points)
    if collapsed > 0:
        warnings.append(f"{collapsed} consecutive duplicate point(s) were collapsed")

    # A "route" of a few metres is almost always a mis-export (a single
    # placemark, or coordinates in the wrong order).  Warn rather than reject:
    # a short depot shuttle is legitimate, and we should not know better than
    # the operator.
    if geometry.total_length_meters < 50:
        warnings.append(
            f"the route is only {geometry.total_length_meters:.0f} m long; "
            "check that the file exported correctly"
        )

    return ParsedRoute(geometry=geometry, warnings=warnings)
