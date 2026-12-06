from pathlib import Path

import pytest

from kinetivo_routes.parsing import (
    ParseError, climb, gpx_stats, guess_license, parse_gpx, parse_incyclist_xml,
)

from .conftest import GPX, XML, make_gpx

EXAMPLE = Path("/Users/andreaswinter/Workspace/privat/kinetivo/examples/FR_Le_petit_Menglonnais")


def test_incyclist_xml_with_html_entities_and_literal_newlines():
    r = parse_incyclist_xml(XML.encode(), "XX_Test_Route.xml")
    assert r.name == "XX_Test_Route"
    assert r.title == "Testroute"
    assert r.country == "FR"
    assert r.video_file == "XX_Test_Route.mp4"
    assert r.gpx_file == "XX_Test_Route.gpx"
    assert r.framerate == 25.0 and r.end_frame == 50
    assert r.infos[0].texts["de"] == "Testroute - Länge: 1 km\nAnstieg: 999 hm"
    assert r.infos[2].texts["de"] == "Walnußplantagen & Berge"
    assert [i.distance_m for i in r.infos] == [20, 100, 300]


def test_title_from_language_attributes_and_gpx_default():
    xml = XML.replace("<title>Testroute</title>", '<title de="Titel DE" en="Title EN" />')
    xml = xml.replace("<gpx-file-path>XX_Test_Route.gpx</gpx-file-path>", "")
    r = parse_incyclist_xml(xml.encode(), "My.xml")
    assert r.title == "Titel DE"
    assert r.gpx_file == "My.gpx"


def test_license_guess():
    r = parse_incyclist_xml(XML.encode())
    g = guess_license(r.infos)
    assert g.license == "CC BY-NC-SA 4.0"
    assert g.source_name == "example.org"
    assert g.source_url == "https://example.org"
    assert "License" in g.attribution


@pytest.mark.parametrize("payload", [
    # external entity (XXE)
    '<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><gpx-import><name>&x;</name></gpx-import>',
    # billion laughs
    '<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><gpx-import><name>&b;</name></gpx-import>',
    # external DTD
    '<?xml version="1.0"?><!DOCTYPE gpx-import SYSTEM "http://evil.example/x.dtd"><gpx-import/>',
    # unknown entity
    "<gpx-import><name>&nosuchentity;</name><video-file-path>a.mp4</video-file-path></gpx-import>",
    # wrong root
    "<kwt><name>x</name></kwt>",
    # not xml
    "this is not xml",
])
def test_malicious_or_invalid_xml_is_rejected(payload):
    with pytest.raises(ParseError):
        parse_incyclist_xml(payload.encode())


@pytest.mark.parametrize("path", ["../secret.mp4", "/etc/passwd", "C:\\x.mp4", "a/../../b.mp4", "http://x/y.mp4"])
def test_path_traversal_in_file_reference(path):
    xml = XML.replace("XX_Test_Route.mp4", path)
    with pytest.raises(ParseError):
        parse_incyclist_xml(xml.encode())


def test_invalid_country_and_framerate():
    with pytest.raises(ParseError):
        parse_incyclist_xml(XML.replace("<country>FR</country>", "<country>France</country>").encode())
    with pytest.raises(ParseError):
        parse_incyclist_xml(XML.replace("<framerate>25.0</framerate>", "<framerate>nan</framerate>").encode())


def test_gpx_stats_computed_not_trusted():
    stats = gpx_stats(parse_gpx(GPX.encode()))
    assert stats.point_count == 20
    assert stats.distance_m == pytest.approx(19 * 11.12, rel=0.01)
    assert stats.ascent_m == pytest.approx(19.0)
    assert stats.descent_m == 0
    assert stats.duration_s == 19
    assert stats.profile[0] == [0.0, 500.0]


def test_ascent_hysteresis_ignores_noise():
    noisy = [500, 500.3, 500.0, 500.3, 500.0, 500.3, 510]
    assert climb(noisy, 0.5)[0] == pytest.approx(10)


@pytest.mark.parametrize("payload", [
    '<?xml version="1.0"?><!DOCTYPE g [<!ENTITY x SYSTEM "file:///etc/passwd">]><gpx><trk><trkseg><trkpt lat="1" lon="1"><ele>&x;</ele></trkpt></trkseg></trk></gpx>',
    '<gpx><trk><trkseg><trkpt lat="1" lon="1"/></trkseg></trk></gpx>',
    '<gpx><trk><trkseg><trkpt lat="100" lon="1"/><trkpt lat="1" lon="1"/></trkseg></trk></gpx>',
    '<gpx><trk><trkseg><trkpt lat="1" lon="1"><ele>abc</ele></trkpt><trkpt lat="1" lon="1"/></trkseg></trk></gpx>',
    '<notgpx/>',
])
def test_bad_gpx_rejected(payload):
    with pytest.raises(ParseError):
        parse_gpx(payload.encode())


def test_gpx_without_elevation_is_ok():
    gpx = make_gpx(5).replace("<ele>", "<x>").replace("</ele>", "</x>")
    stats = gpx_stats(parse_gpx(gpx.encode()))
    assert stats.ascent_m == 0 and stats.profile == []


@pytest.mark.skipif(not EXAMPLE.exists(), reason="example route not available")
def test_real_example():
    r = parse_incyclist_xml((EXAMPLE / "FR_Le_petit_Menglonnais.xml").read_bytes(), "FR_Le_petit_Menglonnais.xml")
    assert r.title == "Menglonnais"
    assert "Länge" in r.infos[0].texts["de"]
    stats = gpx_stats(parse_gpx((EXAMPLE / "FR_Le_petit_Menglonnais.gpx").read_bytes()))
    assert 11900 < stats.distance_m < 12100
    assert 140 < stats.ascent_m < 160  # the English info text claims 365 hm
