"""KML parsing — an untrusted file-upload path.

The security tests here are the point of the module: XML is a hostile format, and
a route upload that resolves external entities is an arbitrary-file-read and SSRF
primitive.
"""

from __future__ import annotations

import pytest

from app.core.exceptions import InvalidRouteError
from app.services.route_parser import parse_kml

MAX_POINTS = 20_000


def kml(body: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>{body}</Document>
</kml>""".encode()


def line_string(coordinates: str) -> str:
    return f"<Placemark><LineString><coordinates>{coordinates}</coordinates></LineString></Placemark>"


VALID_COORDS = "77.5946,12.9716,0 77.6100,12.9800,0 77.6300,12.9900,0"


class TestValidFiles:
    def test_parses_a_simple_linestring(self) -> None:
        parsed = parse_kml(kml(line_string(VALID_COORDS)), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 3
        # KML is lon,lat — the first value is the longitude.
        assert parsed.geometry.points[0] == (77.5946, 12.9716)

    def test_altitude_is_ignored(self) -> None:
        """The third KML coordinate component is altitude.  This platform tracks
        elevation from the *device*, not from the plan, so plan altitude is
        dropped rather than confusingly mixed in.
        """
        parsed = parse_kml(kml(line_string(VALID_COORDS)), max_points=MAX_POINTS)
        assert all(len(p) == 2 for p in parsed.geometry.points)

    def test_computes_length_and_bbox(self) -> None:
        parsed = parse_kml(kml(line_string(VALID_COORDS)), max_points=MAX_POINTS)
        assert parsed.geometry.total_length_meters > 0
        assert parsed.geometry.bounding_box.min_lon == 77.5946

    def test_handles_newline_separated_coordinates(self) -> None:
        """Google Earth exports one coordinate per line with heavy indentation."""
        body = line_string(
            "\n      77.5946,12.9716,0\n      77.6100,12.9800,0\n      77.6300,12.9900,0\n    "
        )
        assert len(parse_kml(kml(body), max_points=MAX_POINTS).geometry.points) == 3

    def test_accepts_older_kml_namespaces(self) -> None:
        """Four KML namespace URIs exist in the wild.  Matching on local names
        accepts all of them instead of failing on a technicality the user cannot
        fix.
        """
        content = f"""<?xml version="1.0"?>
<kml xmlns="http://earth.google.com/kml/2.1"><Document>
  {line_string(VALID_COORDS)}
</Document></kml>""".encode()
        assert len(parse_kml(content, max_points=MAX_POINTS).geometry.points) == 3

    def test_accepts_kml_with_no_namespace(self) -> None:
        content = f"<kml><Document>{line_string(VALID_COORDS)}</Document></kml>".encode()
        assert len(parse_kml(content, max_points=MAX_POINTS).geometry.points) == 3

    def test_joins_multiple_placemarks_with_a_warning(self) -> None:
        """A route exported as several segments is the common real-world case, so
        it is accepted — but the join is surfaced, because a *non*-contiguous
        pair of segments would produce a route with a bogus straight leg.
        """
        body = line_string("0.0,0.0 1.0,0.0") + line_string("1.0,0.0 2.0,0.0")
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 3  # duplicate junction collapsed
        assert any("segments were joined" in w for w in parsed.warnings)

    def test_parses_gx_track(self) -> None:
        body = """<Placemark><gx:Track xmlns:gx="http://www.google.com/kml/ext/2.2">
          <when>2026-01-01T00:00:00Z</when><gx:coord>77.5946 12.9716 0</gx:coord>
          <when>2026-01-01T00:01:00Z</when><gx:coord>77.6100 12.9800 0</gx:coord>
        </gx:Track></Placemark>"""
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 2
        assert any("gx:Track" in w for w in parsed.warnings)


class TestSecurity:
    """The reason ``defusedxml`` is a dependency."""

    def test_rejects_external_entity_expansion(self) -> None:
        """XXE: without a hardened parser this reads a server-side file into the
        route name/geometry, or performs SSRF against an internal endpoint.
        """
        malicious = b"""<?xml version="1.0"?>
<!DOCTYPE kml [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
<kml xmlns="http://www.opengis.net/kml/2.2"><Document>
  <Placemark><LineString><coordinates>&xxe;</coordinates></LineString></Placemark>
</Document></kml>"""
        with pytest.raises(InvalidRouteError) as exc_info:
            parse_kml(malicious, max_points=MAX_POINTS)
        # The message must be actionable, and must not echo the file contents.
        assert "not allowed" in str(exc_info.value.message)
        assert "passwd" not in str(exc_info.value.message)

    def test_rejects_billion_laughs(self) -> None:
        """A 1 KB file that expands to gigabytes of memory."""
        bomb = b"""<?xml version="1.0"?>
<!DOCTYPE kml [
  <!ENTITY a "aaaaaaaaaa">
  <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
  <!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">
  <!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">
]>
<kml><Document><Placemark><LineString><coordinates>&d;</coordinates></LineString></Placemark></Document></kml>"""
        with pytest.raises(InvalidRouteError):
            parse_kml(bomb, max_points=MAX_POINTS)

    def test_rejects_a_dtd_even_without_entities(self) -> None:
        """A DTD has no legitimate place in a KML export, and allowing one keeps
        the entity-expansion surface open.
        """
        with_dtd = b"""<?xml version="1.0"?>
<!DOCTYPE kml SYSTEM "http://attacker.example.com/evil.dtd">
<kml><Document><Placemark><LineString><coordinates>0,0 1,1</coordinates></LineString></Placemark></Document></kml>"""
        with pytest.raises(InvalidRouteError):
            parse_kml(with_dtd, max_points=MAX_POINTS)

    def test_point_count_cap_rejects_rather_than_truncates(self) -> None:
        """Silently keeping the first N points would give the customer a route
        that is not the one they uploaded — and deviation alerts they cannot
        explain.  Rejection is the honest behaviour.
        """
        coordinates = " ".join(f"{i / 1000},{i / 1000}" for i in range(60))
        with pytest.raises(InvalidRouteError) as exc_info:
            parse_kml(kml(line_string(coordinates)), max_points=50)
        message = str(exc_info.value.message)
        assert "exceeds the limit" in message
        assert "50" in message  # tells the user what the limit actually is


class TestMalformedInput:
    def test_empty_file(self) -> None:
        with pytest.raises(InvalidRouteError, match="empty"):
            parse_kml(b"", max_points=MAX_POINTS)

    def test_whitespace_only_file(self) -> None:
        with pytest.raises(InvalidRouteError, match="empty"):
            parse_kml(b"   \n\t  ", max_points=MAX_POINTS)

    def test_not_xml_at_all(self) -> None:
        with pytest.raises(InvalidRouteError, match="not valid XML"):
            parse_kml(b"this is a text file, not a route", max_points=MAX_POINTS)

    def test_truncated_xml(self) -> None:
        with pytest.raises(InvalidRouteError, match="not valid XML"):
            parse_kml(b"<kml><Document><Placemark>", max_points=MAX_POINTS)

    def test_wrong_root_element(self) -> None:
        content = b"<svg><path d='M0,0'/></svg>"
        with pytest.raises(InvalidRouteError, match="Expected a KML document"):
            parse_kml(content, max_points=MAX_POINTS)

    def test_no_geometry(self) -> None:
        body = "<Placemark><name>Just a label</name></Placemark>"
        with pytest.raises(InvalidRouteError, match="No route geometry"):
            parse_kml(kml(body), max_points=MAX_POINTS)

    def test_polygon_only_is_rejected_with_a_specific_message(self) -> None:
        """An area is not a route.  Treating a polygon boundary as a path would
        produce deviation distances that make no sense, so the error explains
        the distinction rather than saying "no geometry found".
        """
        body = """<Placemark><Polygon><outerBoundaryIs><LinearRing>
          <coordinates>0,0 1,0 1,1 0,0</coordinates>
        </LinearRing></outerBoundaryIs></Polygon></Placemark>"""
        with pytest.raises(InvalidRouteError) as exc_info:
            parse_kml(kml(body), max_points=MAX_POINTS)
        assert "LineString" in str(exc_info.value.message)

    def test_single_point_is_rejected(self) -> None:
        with pytest.raises(InvalidRouteError, match="at least two"):
            parse_kml(kml(line_string("77.5946,12.9716")), max_points=MAX_POINTS)

    def test_out_of_range_coordinates_are_skipped_with_a_warning(self) -> None:
        """Partial garbage should not lose the whole upload, but the user must be
        told that points were dropped.
        """
        body = line_string("77.5,12.9 999,999 77.6,13.0 77.7,13.1")
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 3
        assert any("out of range" in w for w in parsed.warnings)

    def test_all_coordinates_invalid_is_an_error(self) -> None:
        with pytest.raises(InvalidRouteError):
            parse_kml(kml(line_string("999,999 888,888")), max_points=MAX_POINTS)

    def test_malformed_tokens_are_skipped(self) -> None:
        body = line_string("77.5,12.9 garbage 77.6,13.0 also,bad,tokens 77.7,13.1")
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) >= 3
        assert parsed.warnings


class TestWarnings:
    def test_duplicate_points_are_collapsed_with_a_warning(self) -> None:
        body = line_string("0,0 0,0 0,0 1,1 1,1 2,2")
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 3
        assert any("duplicate" in w for w in parsed.warnings)

    def test_a_very_short_route_warns_but_is_accepted(self) -> None:
        """A depot shuttle of 30 m is legitimate; the parser should not claim to
        know better than the operator, only flag the likely mis-export.
        """
        body = line_string("77.59460,12.97160 77.59480,12.97170")
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert parsed.geometry.total_length_meters < 50
        assert any("only" in w and "long" in w for w in parsed.warnings)

    def test_a_normal_route_produces_no_warnings(self) -> None:
        parsed = parse_kml(kml(line_string(VALID_COORDS)), max_points=MAX_POINTS)
        assert parsed.warnings == []

    def test_polygon_alongside_a_linestring_is_ignored_with_a_warning(self) -> None:
        body = (
            line_string(VALID_COORDS)
            + """<Placemark><Polygon><outerBoundaryIs><LinearRing>
                 <coordinates>0,0 1,0 1,1 0,0</coordinates>
               </LinearRing></outerBoundaryIs></Polygon></Placemark>"""
        )
        parsed = parse_kml(kml(body), max_points=MAX_POINTS)
        assert len(parsed.geometry.points) == 3
        assert any("Polygon" in w for w in parsed.warnings)
