# coding=utf-8
"""`aot/utils/geo_photo_georef.py` — 사진 EXIF GPS·카메라 값·드론 XMP 해석.

지도에 올린 항공 사진의 자리는 EXIF 위경도와 드론 XMP 에서 온다. 반구 부호를 놓치면 사진이 지구 반대편에
놓이고, 초점거리를 못 읽으면 덮는 면적이 틀린다. 시험용 JPEG 를 Pillow 로 만들어 실제 EXIF 구조를 읽힌다.
"""
import io

import pytest
from PIL import ExifTags, Image

from aot.utils import geo_photo_georef as G

GPS_IFD = ExifTags.IFD.GPSInfo
EXIF_IFD = ExifTags.IFD.Exif
GPS = {v: k for k, v in ExifTags.GPSTAGS.items()}
TAGS = {v: k for k, v in ExifTags.TAGS.items()}


def _jpeg(gps=None, camera=None, xmp=b''):
    img = Image.new('RGB', (64, 48), (90, 120, 60))
    exif = Image.Exif()
    if gps:
        exif[GPS_IFD] = {GPS[k]: v for k, v in gps.items()}
    if camera:
        exif[EXIF_IFD] = {TAGS[k]: v for k, v in camera.items()}
    buf = io.BytesIO()
    img.save(buf, 'JPEG', exif=exif.tobytes())
    return buf.getvalue() + xmp


SOUTH_WEST = {'GPSLatitudeRef': 'S', 'GPSLatitude': (33.0, 52.0, 4.2),
              'GPSLongitudeRef': 'W', 'GPSLongitude': (151.0, 12.0, 36.0), 'GPSAltitude': 58.5}


class TestNumberHelpers:
    @pytest.mark.parametrize('value,expected', [(None, None), ('2.5', 2.5), ((7, 2), 3.5), ((1, 0), None),
                                                ((1, 2, 3), None), (('a', 2), None), ('x', None)])
    def test_to_float(self, value, expected):
        assert G._to_float(value) == expected

    @pytest.mark.parametrize('ref,sign', [('N', 1), ('E', 1), ('S', -1), ('w', -1), (None, 1)])
    def test_dms_to_signed_degrees(self, ref, sign):
        assert G._dms_to_deg((37, 30, 36), ref) == pytest.approx(sign * 37.51)

    def test_bad_dms(self):
        assert G._dms_to_deg(None, 'N') is None
        assert G._dms_to_deg((37,), 'N') is None


class TestExtractFromJpeg:
    def test_exif_gps_in_southern_and_western_hemispheres(self):
        meta = G.extract_photo_metadata(_jpeg(gps=SOUTH_WEST))
        assert meta['lat'] == pytest.approx(-(33 + 52 / 60 + 4.2 / 3600))
        assert meta['lon'] == pytest.approx(-(151 + 12 / 60 + 36 / 3600))
        assert meta['abs_altitude'] == pytest.approx(58.5)
        assert (meta['width'], meta['height']) == (64, 48)

    def test_camera_focal_lengths(self):
        meta = G.extract_photo_metadata(_jpeg(camera={'FocalLength': 4.5, 'FocalLengthIn35mmFilm': 24}))
        assert meta['focal_length'] == pytest.approx(4.5) and meta['focal_35mm'] == 24.0

    def test_drone_xmp_wins_over_exif_and_flight_yaw_is_fallback(self):
        xmp = (b'<x:xmpmeta><rdf:Description drone-dji:GpsLatitude="+37.512345" '
               b'drone-dji:GpsLongitude="127.001" drone-dji:RelativeAltitude="+80.10" '
               b'drone-dji:FlightYawDegree="-12.5" drone-dji:GimbalPitchDegree="-90.0"/></x:xmpmeta>')
        meta = G.extract_photo_metadata(_jpeg(gps=SOUTH_WEST, xmp=xmp))
        assert meta['lat'] == pytest.approx(37.512345) and meta['lon'] == pytest.approx(127.001)
        assert meta['rel_altitude'] == pytest.approx(80.1)
        assert meta['yaw'] == pytest.approx(-12.5) and meta['pitch'] == pytest.approx(-90.0)

    def test_file_like_and_path_sources(self, tmp_path):
        data = _jpeg(gps=SOUTH_WEST)
        p = tmp_path / 'a.jpg'
        p.write_bytes(data)
        assert G.extract_photo_metadata(str(p))['lat'] < 0
        fh = io.BytesIO(data)
        assert G.extract_photo_metadata(fh)['lon'] < 0
        assert fh.tell() == 0                                  # 읽은 뒤 되감는다

    def test_photo_without_metadata(self):
        meta = G.extract_photo_metadata(_jpeg())
        assert 'lat' not in meta and meta.get('has_geo') is False

    def test_missing_file(self, tmp_path):
        meta = G.extract_photo_metadata(str(tmp_path / 'nope.jpg'))
        assert meta['has_geo'] is False and meta['error'].startswith('read failed')

    def test_xmp_without_packet_or_with_garbage_numbers(self):
        assert G._parse_xmp(b'no packet here') == {}
        assert G._parse_xmp(b'<x:xmpmeta GimbalYawDegree="1.2.3"></x:xmpmeta>') == {}
