# coding=utf-8
"""사용자별 API 키 — 1인 다중 키.

예전에는 키가 `users.api_key_hash` 컬럼 하나였다. 사람마다 키를 딱 하나만 가질
수 있다는 뜻이고, 실제로 이런 일이 벌어졌다:

  - 같은 사람이 ChatGPT 와 Claude 에 각각 붙일 수 없다. 한쪽에 키를 넣고 다른
    쪽을 위해 새로 발급하면 **앞의 것이 조용히 죽는다** — 컬럼이 하나라
    재발급이 곧 덮어쓰기이기 때문이다.
  - 어느 클라이언트가 어느 키를 쓰는지 이름을 붙일 수 없어, 키 하나가 미심쩍어도
    무엇을 끊는 것인지 모른 채 끊어야 한다.
  - 유출이 의심될 때 그 키만 끊을 수 없다. 끊으면 그 사람의 모든 연동이 끊긴다.

이 테이블은 키를 사람에게서 떼어내 **1:N** 으로 만든다. 각 키는 이름을 갖고,
개별로 폐기할 수 있으며, 폐기해도 행은 남는다(감사 로그의 과거 기록이 가리키는
대상이 사라지면 안 된다 — geo_binding 의 unbind 가 행을 지우지 않는 것과 같은
이유다).

키 자체는 저장하지 않는다. `users.api_key_hash` 와 같은 규약으로 SHA-256 만
남기고, 평문은 발급 응답에서 한 번 보여준 뒤 서버에 남지 않는다. bcrypt 가
아닌 이유도 같다 — 키가 128바이트 난수라 무차별 대입이 불가능하고, 인증은 매
요청마다 일어나므로 bcrypt 의 의도적 지연이 그대로 응답 지연이 된다.

레거시 컬럼 `users.api_key_hash` 는 아직 남아 있다. 읽기는
`User.find_by_api_key` 가 이 테이블 → 레거시 컬럼 순으로 보고(폴백), 배포한
서버에서 백필이 끝나 폴백이 0 인 것을 확인한 뒤에 컬럼을 제거한다. 지금
지우면 백필 전인 서버의 모든 API 연동이 즉시 끊긴다.
"""
import re
from datetime import datetime

from aot.databases.sqla import db
from aot.databases import CRUDMixin
from aot.databases import set_uuid
from aot.utils.timekit import naive_utc, utc_now

#: 키 스코프. 값을 늘릴 수 있도록 문자열로 둔다(불리언이면 세 번째 값이 필요해질
#: 때 컬럼을 다시 바꿔야 한다).
SCOPE_FULL = 'full'
SCOPE_READONLY = 'readonly'
#: 장치 연결 — 다른 AoT(상위)가 이 서버를 하위 장치로 붙일 때 주는 키. **읽기 전용 +
#: 출력 조작**이다. 설정 변경은 못 한다. 판정은 읽기 전용으로 시작한다(`is_readonly`
#: 가 참) — 그래서 MCP 처럼 "읽기 전용인가" 만 보는 곳은 저절로 좁은 쪽으로 간다.
#: 출력 조작 예외는 요청 가드 한 곳(`app.register_api_key_scope_guard`)에서
#: `device_scope_allows()` 로만 연다. 예외를 넓힐 때는 그 함수 하나만 고친다.
SCOPE_DEVICE = 'device'
SCOPES = (SCOPE_FULL, SCOPE_READONLY, SCOPE_DEVICE)

#: 장치 연결 키가 읽기 밖에서 할 수 있는 요청 — (메서드, 경로 정규식).
#: 출력 하나를 켜고 끄는 REST 경로와, 공유된 카메라의 조작 경로(촬영·PTZ·타임랩스·녹화)다. 그 경로도 역할 권한(edit_controllers)과
#: 그룹 범위(can_operate_device)를 그대로 지난다 — 스코프는 위에 얹는 제한이다.
_DEVICE_SCOPE_WRITES = (
    ('POST', re.compile(r'^/api/outputs/[A-Za-z0-9_-]+/?\Z')),
    # Shared cameras (a camera with share_control on). The share flag is checked in the
    # route - the guard only sees method and path. PTZ preset set / remove never match.
    ('POST', re.compile(r'^/api/cameras/shared/[A-Za-z0-9_-]+/(capture|timelapse|record)/?\Z')),
    ('POST', re.compile(r'^/api/cameras/shared/[A-Za-z0-9_-]+/ptz/(move|keepalive|stop|goto)/?\Z')),
)


def device_scope_allows(method, path):
    """장치 연결 키가 이 쓰기 요청을 해도 되는지."""
    method = (method or '').upper()
    return any(m == method and pattern.match(path or '')
               for m, pattern in _DEVICE_SCOPE_WRITES)
#: 걷어 낸 범위 — 이 값으로 발급된 행이 남아 있어도 읽기 전용으로 본다(전체 권한으로 넓어지지 않게).
#: 'twin_ingest': 옛 트윈 노드 키(읽기 전용 + `/api/twin/ingest` 쓰기). 수신 API 와 함께 걷어 냈다
#: (2026-10-24, 트윈 계획서 §9.19). 새로 발급하지 않으며 마이그레이션은 없다.
RETIRED_READONLY_SCOPES = ('twin_ingest',)

#: 도구 묶음(외부 MCP 에 보여 줄 도구의 범위). 값은
#: `aot.tools.tool_registry.TOOL_PROFILES` 와 같아야 한다(검사가 대조한다).
#: 모델이 도구 계층을 import 하지 않도록 여기에도 적는다.
TOOL_PROFILE_OPERATIONS = 'operations'
TOOL_PROFILE_CONFIGURATION = 'configuration'
#: 가벼움 — 운영과 같은 일을 하되 처음 싣는 목록만 작다(tool_registry 주석).
TOOL_PROFILE_LITE = 'lite'
TOOL_PROFILES = (TOOL_PROFILE_OPERATIONS, TOOL_PROFILE_CONFIGURATION,
                 TOOL_PROFILE_LITE)
#: 설정 모듈(2026-09-29) — `tool_registry.TOOL_MODULES` 와 같아야 한다(검사가
#: 대조한다). 순서가 저장 순서·화면 순서다.
TOOL_MODULES = ('plots', 'map', 'automation', 'devices', 'dashboard',
                'library', 'admin')
#: 묶음 값에서 운영과 모듈을 잇는 기호(tool_registry.TOOL_PROFILE_SEP).
TOOL_PROFILE_SEP = '+'


#: Where a request may be approved when the approval arrives through this key.
#: chat = in the conversation, typed or spoken (default); web_physical = requests that move
#: equipment only on the AoT screen; web = every request only on the AoT screen.
#: Only API keys carry this. Signed-in connections (OAuth, e.g. a claude.ai connector used by
#: voice) have no such setting on purpose, so voice approval always works there.
APPROVAL_CHAT = 'chat'
APPROVAL_WEB_PHYSICAL = 'web_physical'
APPROVAL_WEB = 'web'
APPROVAL_CHANNELS = (APPROVAL_CHAT, APPROVAL_WEB_PHYSICAL, APPROVAL_WEB)


def tool_profile_columns(value, modules=None):
    """묶음 값(또는 옛 두 값 + 켤 모듈) → 저장할 두 칸 (tool_profile, tool_modules).

    value 는 'operations' / 'configuration' / 'operations+plots+map'. modules 를
    따로 주면 그것을 더한다(화면의 체크박스). 모르는 값·모듈은 버려 좁힌다 —
    scope 와 같은 원칙. 모듈을 전부 켜면 'configuration' 으로 적는다: 앞으로
    생길 모듈까지 받는 "더하기" 뜻이 전부 체크한 사람의 뜻이기도 하다."""
    if value == TOOL_PROFILE_CONFIGURATION:
        return TOOL_PROFILE_CONFIGURATION, None
    if value == TOOL_PROFILE_LITE:
        return TOOL_PROFILE_LITE, None      # 가벼움에는 모듈을 켜지 않는다
    chosen = set(modules or ())
    if isinstance(value, str):
        head, _sep, rest = value.partition(TOOL_PROFILE_SEP)
        if head == TOOL_PROFILE_OPERATIONS and rest:
            chosen.update(rest.split(TOOL_PROFILE_SEP))
    chosen &= set(TOOL_MODULES)
    if chosen == set(TOOL_MODULES):
        return TOOL_PROFILE_CONFIGURATION, None
    if not chosen:
        return TOOL_PROFILE_OPERATIONS, None
    return TOOL_PROFILE_OPERATIONS, ','.join(
        m for m in TOOL_MODULES if m in chosen)


def tool_profile_spec(value, modules=None):
    """저장될 두 칸을 묶음 값 하나로('operations+plots' 등) — 감사 기록용.
    tool_registry.compose_tool_profile 과 같은 정규화다(검사가 대조한다)."""
    profile, stored = tool_profile_columns(value, modules)
    if not stored:
        return profile
    return TOOL_PROFILE_SEP.join([profile] + stored.split(','))


class UserAPIKey(CRUDMixin, db.Model):
    """한 사용자가 가진 API 키 하나.

    @phase active
    @stability stable
    @dependency User
    """
    __tablename__ = "user_api_key"
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, primary_key=True)
    unique_id = db.Column(db.String(36), nullable=False, unique=True,
                          default=set_uuid)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'),
                        nullable=False, index=True)

    # 사람이 붙이는 이름. "ChatGPT", "Claude Desktop" 처럼 **어디에 꽂았는지** 를
    # 적는 자리다. 이름이 없으면 키를 끊을 때 무엇이 끊기는지 알 수 없다.
    name = db.Column(db.String(64), default=None)

    # 키의 SHA-256(hex). 평문은 발급 시 1회만 노출되고 저장하지 않는다.
    key_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)

    # 이 키로 무엇을 할 수 있는가. 'full' = 그 사용자의 권한 그대로,
    # 'readonly' = 읽기만.
    #
    # 키에 스코프가 없던 동안 API 키는 **그 사용자의 전 권한**이었다
    # (`load_user_from_request` 가 키로 User 를 찾아 그대로 로그인시킨다).
    # 그래서 다른 AoT 서버의 데이터를 받아오기만 하려 해도 상대에게 내 장치
    # 제어권까지 함께 넘겨야 했다 — 원격 AoT 수집 연결이 정확히 그 경우다.
    # 읽기 전용 계정을 따로 만들라는 안내로 때워 왔지만, 계정을 하나 더 만드는
    # 일과 키 하나를 좁히는 일은 부담이 다르다.
    #
    # 기본값은 'full' 이다. 이미 발급된 키의 동작이 업그레이드로 조용히 바뀌면
    # 돌던 연동이 끊긴다.
    scope = db.Column(db.String(16), nullable=False, default=SCOPE_FULL,
                      server_default=SCOPE_FULL)

    # 외부 MCP 에 보여 줄 도구 묶음 — 'operations'(일상 운영) 또는
    # 'configuration'(운영 + 설정·작성). scope 와 다른 축이다: scope 는 무엇을
    # 해도 되는가(보안 경계), 이것은 무엇을 목록에 싣는가(표면)다.
    #
    # NULL 은 "아직 배정 전" 이다. 칸이 생기기 전에 발급된 키는 기동 때
    # `mcp_auth.backfill_key_tool_profiles` 가 최근 사용 기록을 보고 한 번
    # 채운다 — 발급된 키의 동작을 업그레이드로 조용히 바꾸지 않기 위해서다.
    # 채워지기 전에 들어온 연결은 운영으로 본다(mcp_auth.key_tool_profile).
    tool_profile = db.Column(db.String(16), default=None, nullable=True)

    # 운영 키가 더 켠 설정 모듈 — 쉼표 목록('plots,map', TOOL_MODULES 순서).
    # NULL/빈 값 = 모듈 없음. tool_profile 이 'configuration' 이면 보지 않는다
    # (언제나 모듈 전부 — 모듈이 늘어도 저절로 포함된다). p6_80.
    #
    # 칸을 따로 두고 tool_profile 을 두 값으로 남긴 이유: (1) 기존 키는 변환
    # 없이 뜻이 같다, (2) 이 칸을 모르는 옛 코드로 되돌려도 'operations' 로만
    # 읽혀 **좁아질 뿐 넓어지지 않는다**, (3) 배정 전(NULL) 백필 규칙이 그대로다.
    # JSON 이 아니라 쉼표 목록인 이유: 식별자 몇 개의 평평한 집합이라 SQL 에서
    # 그대로 읽히고(LIKE 로 찾을 수 있다) DB 마다 JSON 칸 차이를 탈 일이 없다.
    tool_modules = db.Column(db.String(128), default=None, nullable=True)

    # Where approvals sent through this key count (APPROVAL_CHANNELS, p7_25).
    # NULL = chat, so existing keys keep approving in the conversation and by voice.
    approval_channel = db.Column(db.String(16), default=None, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # 폐기 시각. 행을 지우지 않고 여기에 시각을 적는다 — 지우면 "이 키는 언제
    # 끊겼나" 를 나중에 물을 수 없고, 같은 해시를 다시 발급받는 사고도 막지
    # 못한다(unique 제약이 사라지므로).
    revoked_at = db.Column(db.DateTime, default=None)

    def __repr__(self):
        state = 'revoked' if self.revoked_at else 'active'
        return "<UserAPIKey(id={s.id}, user_id={s.user_id}, name='{s.name}', {st})>".format(
            s=self, st=state)

    @property
    def is_active(self):
        return self.revoked_at is None

    @property
    def is_readonly(self):
        # 걷어 낸 범위(옛 트윈 키)도 읽기 전용으로 센다 — 요청 가드·MCP 쓰기 가드가 같은 판정을 쓴다.
        # 모르는 값은 여기서 좁히지 않는다(발급 한 곳에서 좁힌다 — test_unknown_scope_is_not_treated_as_readonly).
        # 장치 연결 키도 읽기 전용으로 센다 — 출력 조작 예외는 요청 가드만 연다(SCOPE_DEVICE 주석).
        return (self.scope in (SCOPE_READONLY, SCOPE_DEVICE)
                or self.scope in RETIRED_READONLY_SCOPES)

    @property
    def is_device_link(self):
        return self.scope == SCOPE_DEVICE

    @property
    def effective_approval_channel(self):
        """Empty = chat. A value this version does not know is read as the narrowest one."""
        if not self.approval_channel:
            return APPROVAL_CHAT
        return (self.approval_channel if self.approval_channel in APPROVAL_CHANNELS
                else APPROVAL_WEB)

    def change_settings(self, tool_profile, approval_channel=None):
        """Apply a new tool set and, when given, a new approval channel → (before, after) for the
        audit log. The channel is listed only when it changed. The caller commits."""
        def view():
            return {'tool_profile': self.tool_profile_spec,
                    'tool_modules': list(self.effective_tool_modules)}
        before, was = view(), self.effective_approval_channel
        self.tool_profile, self.tool_modules = tool_profile_columns(tool_profile)
        if approval_channel:                     # not sent = unchanged
            self.approval_channel = approval_channel
        after = view()
        if self.effective_approval_channel != was:
            before['approval_channel'] = was
            after['approval_channel'] = self.effective_approval_channel
        return before, after

    @property
    def effective_tool_profile(self):
        """화면에 보일 묶음 — 배정 전(NULL)이면 연결이 실제로 받는 운영."""
        return (self.tool_profile if self.tool_profile in TOOL_PROFILES
                else TOOL_PROFILE_OPERATIONS)

    @property
    def effective_tool_modules(self):
        """이 키에 켜진 설정 모듈(TOOL_MODULES 순서의 tuple) — 화면 체크박스용.

        연결이 실제로 받는 것과 같은 규칙이다(mcp_auth.key_tool_profile):
        'configuration' 은 전부, 운영은 모듈 칸의 아는 모듈, 배정 전은 없음."""
        profile = self.effective_tool_profile
        if profile == TOOL_PROFILE_CONFIGURATION:
            return TOOL_MODULES
        stored = {m.strip() for m in (self.tool_modules or '').split(',')}
        return tuple(m for m in TOOL_MODULES if m in stored)

    @property
    def tool_profile_spec(self):
        """감사 기록·화면용 묶음 값('operations+plots' 등). 모듈을 전부 켠
        운영 키는 'configuration' 으로 읽는다(tool_registry 와 같은 정규화)."""
        return tool_profile_spec(self.effective_tool_profile,
                                 self.effective_tool_modules)

    @classmethod
    def find_active(cls, raw_key):
        """제시된 평문 키에 해당하는 **살아 있는** 키 행. 없으면 None.

        `User.find_by_api_key` 가 사용자를 돌려주는 것과 달리 이쪽은 키 행을
        돌려준다 — 스코프를 알아야 하는 호출자(요청 가드)를 위해서다. 검증
        규칙은 같은 곳에 두 벌로 두지 않도록 여기서만 판단한다.
        """
        if not raw_key:
            return None
        import hmac

        from .user import User
        candidate = User.hash_api_key(raw_key)
        row = cls.query.filter_by(key_hash=candidate).first()
        if row is None or not hmac.compare_digest(row.key_hash or '', candidate):
            return None
        if row.revoked_at is not None:
            return None
        return row

    def revoke(self):
        """이 키를 폐기한다. 이미 폐기됐으면 시각을 덮어쓰지 않는다 —
        최초 폐기 시각이 감사상 의미 있는 값이다."""
        if self.revoked_at is None:
            self.revoked_at = naive_utc(utc_now())
        return self
