# coding=utf-8
"""이 장치에서 쓸 수 있는 카메라 종류·감지 (카메라 페이지가 쓴다).

옛 `aot/camera` 패키지에서 화면이 실제로 쓰던 부분만 남긴 것이다(26-11 처분).
"""
import os
import shutil
import subprocess
from typing import List, Dict, Optional

from flask_babel import lazy_gettext as lg

# 현재 파이 OS 는 `rpicam-*` 이고 `libcamera-*` 는 예전 이름(별칭)이다. 둘 다 찾는다.
CAMERA_BINARY_CANDIDATES = {
    'still': ('rpicam-still', 'libcamera-still'),
    'vid': ('rpicam-vid', 'libcamera-vid'),
    'hello': ('rpicam-hello', 'libcamera-hello'),
}
_EXTRA_PATHS = ('/usr/bin', '/usr/local/bin')


def apply_capture_props(capture, props):
    """`(cv2 속성 번호, 값)` 목록을 VideoCapture 에 적용한다. 값이 None 인 것은 건너뛴다.

    모델 기본값이 None 인 노출·게인·색조를 그대로 넘기면 TypeError 가 난다.
    """
    for prop, value in props:
        if value is None:
            continue
        capture.set(prop, value)


# rpicam 이 받는 --awb 값. 옛 raspistill 용 이름(sun·cloud)은 대응값으로 바꾸고,
# 대응이 없는 것(shade·flash·horizon)은 None(옵션을 넘기지 않음).
_RPICAM_AWB_VALID = ('auto', 'incandescent', 'tungsten', 'fluorescent', 'indoor',
                     'daylight', 'cloudy')
_RPICAM_AWB_LEGACY = {'sun': 'daylight', 'sunlight': 'daylight', 'cloud': 'cloudy'}


def rpicam_awb(value):
    """저장된 화이트밸런스 값을 rpicam `--awb` 인자로. 쓸 수 없으면 None."""
    value = _RPICAM_AWB_LEGACY.get(value, value)
    return value if value in _RPICAM_AWB_VALID else None


class CameraBinaryMissing(RuntimeError):
    """CSI 카메라 명령(rpicam-*/libcamera-*)이 이 장치에 없다."""


def resolve_camera_binary(kind: str) -> Optional[str]:
    """`still`|`vid`|`hello` 에 해당하는 실행 파일의 전체 경로. 없으면 None.

    rpicam-* 를 먼저, 없으면 libcamera-* 를 쓴다. 서비스의 PATH 가 짧아도
    /usr/bin·/usr/local/bin 은 본다.
    """
    search = os.pathsep.join([os.environ.get('PATH', '')] + list(_EXTRA_PATHS))
    for name in CAMERA_BINARY_CANDIDATES[kind]:
        found = shutil.which(name, path=search)
        if found:
            return found
    return None


def require_camera_binary(kind: str) -> str:
    """resolve_camera_binary 와 같지만 없으면 읽기 쉬운 (번역된) 오류를 던진다."""
    found = resolve_camera_binary(kind)
    if found is None:
        raise CameraBinaryMissing(str(lg(
            'Camera command not found: install rpicam-apps (%(names)s).',
            names=' / '.join(CAMERA_BINARY_CANDIDATES[kind]))))
    return found

class PlatformDetector:
    """Detect hardware platform and manage available camera type listings.

    @phase active
    @stability stable
    """

    @staticmethod
    def detect_platform() -> str:
        """Detect the current hardware platform type."""
        if os.path.exists('/.dockerenv'):
            return 'docker'

        try:
            if os.path.exists('/proc/cpuinfo'):
                with open('/proc/cpuinfo', 'r') as f:
                    cpuinfo = f.read()
                    if 'Raspberry Pi' in cpuinfo or 'BCM' in cpuinfo:
                        return 'raspberry_pi'
        except Exception:
            pass

        if os.path.exists('/etc/debian_version'):
            return 'debian_pc'

        return 'unknown'

    @staticmethod
    def get_camera_types_for_platform(platform_type: str,
                                      include_legacy: bool = True) -> List[Dict]:
        """Return available camera types for the given platform."""
        from aot.utils.camera_types import CAMERA_TYPES

        available_types = []
        for camera_type, config in CAMERA_TYPES.items():
            if not include_legacy and config.get('category') == 'legacy':
                continue

            if config['platform'] == 'all' or config['platform'] == platform_type:
                type_info = {
                    'type': camera_type,
                    'display_name': config['display_name'],
                    'description': config.get('description', ''),
                    'platform': config['platform'],
                    'category': config.get('category', 'modern'),
                    'deprecated': config.get('deprecated', False)
                }
                if config.get('deprecated'):
                    type_info['recommended_alternative'] = config.get('recommended_alternative')
                    type_info['deprecation_message'] = config.get('deprecation_message')
                
                available_types.append(type_info)

        return available_types

    @staticmethod
    def detect_available_cameras() -> List[Dict]:
        """Detect physically available cameras on the system."""
        available = []

        # USB/내장 웹캠 감지 (v4l2)
        try:
            result = subprocess.run(
                ['v4l2-ctl', '--list-devices'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0:
                # v4l2-ctl output parser
                lines = result.stdout.split('\n')
                current_device_name = ""
                for line in lines:
                    if line and not line.startswith('\t'):
                        current_device_name = line.strip()
                    elif '/dev/video' in line:
                        device_path = line.strip()
                        available.append({
                            'type': 'usb_webcam',
                            'device': device_path,
                            'name': f'{current_device_name} ({device_path})'
                        })
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        # Raspberry Pi CSI 카메라 감지
        try:
            hello = resolve_camera_binary('hello')
            if hello is None:
                raise FileNotFoundError('rpicam-hello')
            result = subprocess.run(
                [hello, '--list-cameras'],
                capture_output=True, text=True, timeout=5
            )
            if result.returncode == 0 and 'Available cameras' in result.stdout:
                available.append({
                    'type': 'rpi_csi',
                    'device': 'csi',
                    'name': 'Raspberry Pi CSI Camera'
                })
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        return available
