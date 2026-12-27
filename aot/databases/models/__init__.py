# coding=utf-8
#
#
#  Copyright (C) 2015-2020 Kyle T. Gabriel <mycodo@kylegabriel.com>
#
#  This file is part of Mycodo
#
#  Mycodo is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mycodo is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mycodo. If not, see <http://www.gnu.org/licenses/>.
#
#  Contact at kylegabriel.com
#

import contextlib
import fcntl
import subprocess

import sqlalchemy
from flask import current_app
from sqlalchemy import and_

from aot.config import ALEMBIC_VERSION
from aot.config import INSTALL_DIRECTORY
from aot.config import SQL_DATABASE_AOT
from aot.config import USER_ROLES
from aot.config_devices_units import UNIT_CONVERSIONS
from aot.databases.sqla import db
from .alembic_version import AlembicVersion
from .api_key import APIKey
from .calendar_integration import UserCalendarConnection
from .calendar_integration import CalendarEventLink
from .camera import Camera
from .camera_driver import CameraDriver
from .camera_event import CameraEvent
from .controller import CustomController
from .controller import FunctionChannel
from .dashboard import Dashboard
from .dashboard import Widget
from .device_member import DeviceMember
from .display_order import DisplayOrder
from .function import Actions
from .function import Conditional
from .function import ConditionalConditions
from .function import Function
from .function import FunctionRuntimeState
from .function_cumulative import FunctionCumulativeState
from .function import Trigger
from .input import Input
from .input import InputChannel
from .measurement import Conversion
from .measurement import DeviceMeasurements
from .measurement import Measurement
from .measurement import Unit
from .method import Method
from .method import MethodData
from .misc import EnergyUsage
from .misc import Misc
from .user import User
from .user_api_key import UserAPIKey
from .user_group import GroupGrant
from .user_group import UserGroup
from .user_group import UserGroupMember
from .notes import NoteTags
from .notes import Notes
from .note_schedule_link import NoteScheduleLink
from .geo_containment_cache import GeoContainmentCache
from .notice import NoticePost
from .notice import NoticePoll
from .notice import NoticePollOption
from .notice import NoticePollVote
from .notice import NoticeReply
from .notice import NoticeAck
from .ai_screen_card import AIScreenCard
from .ai_card_attachment import AICardAttachment
from .geo import GeoMap
from .geo import GeoSetting
from .geo import GeoShape
from .geo import GeoLayer
from .geo import GeoFacility
from .geo import GeoModelAsset
from .geo_binding import GeoBinding
from .geo_journal import GeoJournal
from .equipment_product import EquipmentProduct
from .geo_plot import GeoPlot
from .geo_plot_stage_event import GeoPlotStageEvent
from .geo_field_path import GeoFieldPath
from .device_panel import DevicePanel
from .geo_marker_position import GeoMarkerPosition
from .geo_program import GeoProgram
from .twin_config import TwinConfig
from .fc_calibration import FcCalEvent, FcCalibration, FcCalibrationSite
from .twin_scenario import TwinRun, TwinScenario
from .target_alias import TargetAlias
from .geo_favorite import GeoFavorite
from .geo_saved_route import GeoSavedRoute
from .media_caption import MediaCaption
# 옛 이름 — 한 릴리스 동안만 남긴다(p6_43 에서 관리 프로그램으로 넓혔다).
GeoCropProgram = GeoProgram
from .output import Output
from .output import OutputChannel
from .pid import PID
from .remote import Remote
from .remote_access_token import RemoteAccessToken
from .role import Role
from .smtp import SMTP
from .ai import AIAgent
from .ai import AIHistory
from .ai import AIEntry
from .ai import AIRoleConfig       # Layer 2 Hybrid Loader — SBS-002_V2
from .ai import AIActionRegistry   # Layer 2 Hybrid Loader — SBS-002_V2
from .ai_skeleton import AIAgentSkeleton  # [TASK_254_FIX] Restore missing registration
from .ai_task import AITask
from .scheduler import SchedulerJobMeta
from .scheduler import SchedulerAuditLog
from .ai_settings import AIGlobalSettings
from .mcp_external_account import MCPExternalAccount
from .oauth_embedded import OAuthClient, OAuthCode, OAuthGrant
from .ai_domain_glossary import AIDomainGlossary
from .ai_user_profile import AIUserProfile
from .ai_context_record import AIContextRecord
from .ai_context_source import AIContextSource, SourceType
from .ai_library_sync_log import AILibrarySyncLog
from .ai_knowledge_chunk import AIKnowledgeChunk
from .ai_facility_learning import AIFacilityLearning
from .ai_feedback_event import AIFeedbackEvent
from .ai_onboarding_record import AIOnboardingRecord
from .mcp_server import MCPServer
from .mcp_server import AgentMCPAccess
from .ai_summary import AISystemSummary
from .ai_summary import AISystemSummaryFeedback
from .ai_error_feedback import AIErrorFeedback
# from .ai_memory import AIUserSemanticMemory   # Layer 3 — SBS-002_V2
# from .ai_memory import AIGlossaryOverride     # Layer 3 — SBS-002_V2
from .tab import Tab
from .user_string_translation import UserStringTranslation
from .orch_device import OrchDevice
from .orch_workflow import OrchWorkflow
from .orch_task import OrchTask
from .ekg import HumanNote, DaemonEvent, PatternCluster, EdgeRecord  # Phase 5 EKG
from .ext_smartfarm_setpoints import ExtSmartfarmSetpoints  # Phase 2a EXT-KR-01
from .ext_nongsaro_guides import ExtNongsaroGuides          # Phase 2b EXT-KR-02
from .ext_pest_alerts import ExtPestAlerts              # Phase 2b EXT-KR-03
from .tier_adaptive_storage import TierDecision            # Adaptive Document Storage
from .tier_adaptive_storage import DocumentAccessLog
from .tier_adaptive_storage import AdaptiveStorageSettings
from .cold_storage import ColdDocuments                     # Tier 3 (Cold/Archive)
from .cold_storage import ArchiveIndex
from .cold_storage import ArchiveAuditLog
from .mcp_audit import MCPAuditLog, MCPConfirmation
from .audit import AuditLog
from .ai_advice import AIAdvice
from .geo_facility_setpoint import GeoFacilitySetpoint



@contextlib.contextmanager
def _startup_db_lock():
    """File lock serializing the one-time, first-boot DB setup across processes.

    gunicorn forks several worker processes that each independently call
    alembic_upgrade_db() and populate_db() at startup. Against a completely
    empty DB volume this is a race on every "does this row/table exist yet"
    check followed by a create — two workers can both see nothing there and
    both try to create it. Observed in practice (2026-09-18) as two separate
    crashes with GUNICORN_WORKERS=2 against a fresh volume:
      - alembic_upgrade_db(): both workers see "no such table:
        alembic_version" and both run `db.create_all()`; the loser gets
        "table alembic_version already exists".
      - populate_db(): both workers see zero Role rows and both insert the
        same default roles; the loser gets "UNIQUE constraint failed:
        roles.id".
    Either crash kills that worker during gunicorn's boot barrier, which
    gunicorn treats as "Worker failed to boot" and shuts the whole master
    down — the container dies. `restart: "no"` (as in the E2E/prod compose
    files) means nothing brings it back.

    The lock file lives next to the database file so every worker (and any
    other process that imports this module) blocks on the same lock
    regardless of who gets there first. Once the first caller has finished
    creating/populating, later callers just see everything already exists
    and take the fast idempotent no-op path — so the lock only matters on
    the very first boot, and costs nothing afterward beyond an flock/funlock
    pair.

    @phase active
    """
    lock_path = f"{SQL_DATABASE_AOT}.migrate.lock"
    with open(lock_path, 'a+') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def alembic_upgrade_db(app):
    """Upgrade the SQLite database schema to the current ALEMBIC_VERSION using Alembic.

    Checks the alembic_version row; if absent, empty, or mismatched, runs the
    upgrade script. Idempotent — safe to call on every startup. Serialized
    across processes by _startup_db_lock() — see that docstring.

    Fresh installs and existing installs take deliberately different paths (see
    the two branches below) — collapsing them caused the 2026-08-18 bug where
    both a brand-new database AND an existing one being upgraded across a
    migration that adds a table got stuck silently two revisions behind head
    (`db.create_all()` had already created the table from the current models,
    so alembic's own `CREATE TABLE` for that same table failed with "already
    exists" and the version was never bumped — indistinguishable from success
    to the caller, since the subprocess failure is only logged, not raised).

    @phase active
    """
    with _startup_db_lock():
        _alembic_upgrade_db_locked(app)


def _alembic_upgrade_db_locked(app):
    """Body of alembic_upgrade_db(), run while holding the startup DB lock.

    @phase active
    """

    def run_alembic(subcommand, version):
        """Run `aot/scripts/upgrade_commands.sh <subcommand> <version>`."""
        command = '/bin/bash {path}/aot/scripts/upgrade_commands.sh {sub} {version}'.format(
            path=INSTALL_DIRECTORY, sub=subcommand, version=version)
        try:
            upgrade = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True)
            stdout, stderr = upgrade.communicate()
            if upgrade.returncode == 0:
                app.logger.info(f"Alembic {subcommand} successful.")
            else:
                app.logger.error(f"Alembic {subcommand} failed with return code {upgrade.returncode}")
                app.logger.error(f"STDOUT: {stdout.decode()}")
                app.logger.error(f"STDERR: {stderr.decode()}")
        except Exception as e:
            app.logger.error(f"Exception during alembic {subcommand}: {e}")

    def upgrade_alembic():
        """Run alembic database upgrade (existing database, no DDL from create_all() involved)."""
        app.logger.info(f"Database version mismatch or missing. Running alembic upgrade to {ALEMBIC_VERSION}...")
        # 목표를 ALEMBIC_VERSION 으로 명시한다. 'head' 를 쓰면 폐기된 구 계보의
        # p5_52 가 두 번째 head 로 남아 있어 "Multiple head revisions" 로 실패한다
        # (26.06.0 재베이스라인에서 p6_00.down_revision=None 으로 계보를 분리한 결과).
        run_alembic('update-alembic', ALEMBIC_VERSION)

    with app.app_context():
        try:
            alembic = AlembicVersion.query.first()
        except sqlalchemy.exc.OperationalError as e:
            if 'no such table' not in str(e).lower():
                raise
            # 완전 신규 설치 — alembic_version 테이블조차 없다. 실측(2026-08-18)
            # 으로 확인됨: `p6_00_rebaseline` 는 스키마를 처음부터 다 만들지 않고
            # 그 이전부터 있던 베이스 테이블(예: misc·roles)이 이미 있다고 가정한
            # 채 그 위에 증분 변경(ALTER 등)만 쌓는다. 그래서 여기서는 db.create_all()
            # 로 현재 모델 기준 최종(head) 스키마를 한 번에 만들고, alembic 은
            # DDL 을 다시 실행하지 않고 그 상태를 head 로 **스탬프만** 한다 —
            # 'upgrade' 로 리비전을 처음부터 재생하면 create_all() 이 이미 만든
            # 테이블(특히 최근 추가된 신규 테이블)과 부딪혀 "already exists" 로
            # 실패하고 버전은 갱신되지 않는다. 이 경로로 만들어진 테이블 중 일부는
            # SQLAlchemy 기본 인덱스 명명 규칙을 쓰므로 alembic 마이그레이션이
            # 명시한 인덱스 이름과 다를 수 있다(기능에는 영향 없음, 인덱스를 이름
            # 으로 참조하는 향후 마이그레이션이 있다면 유의).
            db.session.rollback()
            app.logger.info("No alembic_version table found (fresh install). Creating schema from models and stamping to head...")
            db.create_all()
            run_alembic('stamp-alembic', ALEMBIC_VERSION)
            return

        if alembic:  # If alembic_version table has an entry
            if alembic.version_num == '':
                app.logger.info("Alembic version entry empty. Deleting and upgrading...")
                alembic.delete()
                upgrade_alembic()
            elif alembic.version_num != ALEMBIC_VERSION:  # Not current version
                app.logger.info(f"Database version ({alembic.version_num}) does not match expected ({ALEMBIC_VERSION}). upgrading...")
                upgrade_alembic()
            else:
                app.logger.info(f"Database version ({alembic.version_num}) is up to date.")
        else:
            app.logger.info("No alembic version found in database. Upgrading...")
            upgrade_alembic()


def insert_or_ignore(an_object, a_session):
    """Insert an object, rolling back on IntegrityError (duplicate key) without raising.

    Mimics SQLite's INSERT OR IGNORE semantics. Logs debug messages for duplicate
    violations and other errors. Use for idempotent seeding of unique rows.

    @phase active
    """

    a_session.add(an_object)

    try:
        a_session.commit()
    except sqlalchemy.exc.IntegrityError as e:
        # Ignore duplicate primary key
        # This is the same as the 'INSERT OR IGNORE'
        current_app.logger.debug("An error occurred when committing changes to a database: "
                                 "{err}".format(err=e))
        a_session.rollback()
    except Exception as e:
        current_app.logger.error("Exception in 'insert_or_ignore'' call.  Error: '{err}'".format(err=e))
        # Something else went wrong!!
        a_session.rollback()
        raise


def init_db():
    """Create all tables defined by registered SQLAlchemy models if they do not exist.

    @phase active
    """
    db.create_all()


def drop_db():
    """Drop all tables from the database. Use with caution — this is destructive.

    @phase active
    """
    db.drop_all()


def _host_timezone_name():
    """설치 시점의 **호스트 시간대**를 IANA 이름으로. 모르면 'UTC'.

    `Misc.timezone` 은 모델 기본값이 'UTC' 이고, 지금까지 설치 과정 어디에서도
    이 값을 채우지 않았다. 그래서 OS 가 `Asia/Seoul` 로 맞춰져 있어도 새로 깐
    AoT 는 사람이 설정 화면에 들어가 손으로 고르기 전까지 UTC 로 돌았다.
    이 값은 표시용이 아니다 — 데몬 로그의 asctime(`utils/logging_setup.py`),
    감사로그 표시(`routes_page.page_audit_log`), 시퀀스·타이머의 창/격자
    (`utils/timekit.resolve_tz` 의 시스템 폴백)가 전부 여기에 달려 있다.

    실측(2026-09-21): 새로 설치한 장치가 시스템은 KST 인데
    `Misc.timezone='UTC'` 로 남아, 다른 서버(Asia/Seoul)에서 원격으로 밸브를
    조작하면 같은 사건이 두 서버 화면에 9시간 차로 찍혔다. 두 기록을 맞춰 보는
    일이 곧 원격 제어 장애 조사이므로, 이 어긋남은 단순한 표시 문제가 아니다.

    검출은 세 곳을 이 순서로 본다(이 앱이 도는 곳은 Debian/RPi/컨테이너다):

      1. 환경변수 `TZ` — 컨테이너에서 유일하게 믿을 수 있는 신호다.
         `docker-compose.yml` 은 `TZ=Asia/Seoul` 을 주지만 이미지의
         `/etc/localtime` 은 tzdata 재설정을 하지 않는 한 `Etc/UTC` 그대로다
         (실측: 데몬 컨테이너에서 `date` 는 KST, `realpath /etc/localtime`
         은 Etc/UTC). 파일부터 보면 컨테이너는 늘 UTC 로 잘못 읽힌다.
      2. `/etc/timezone` — Debian/RPi 네이티브 설치의 정본.
      3. `/etc/localtime` 심볼릭 링크가 가리키는 zoneinfo 경로.

    어느 쪽도 못 읽거나 pytz 가 모르는 이름이면 기존 동작대로 'UTC' 를 쓴다 —
    설치를 막을 만한 일이 아니다.
    """
    import os

    candidate = (os.environ.get('TZ') or '').strip() or None

    if not candidate:
        try:
            with open('/etc/timezone') as f:
                candidate = f.read().strip()
        except Exception:
            candidate = None

    if not candidate:
        try:
            target = os.path.realpath('/etc/localtime')
            marker = '/zoneinfo/'
            if marker in target:
                candidate = target.split(marker, 1)[1]
        except Exception:
            candidate = None

    if not candidate:
        return 'UTC'

    try:
        import pytz
        pytz.timezone(candidate)
    except Exception:
        return 'UTC'
    return candidate


def populate_db():
    """Insert default rows into Role, AlembicVersion, DisplayOrder, Misc, and other tables.

    Creates initial system configuration records if they are not already present.
    Idempotent for known roles (updates existing records). Must be called after
    init_db(). Serialized across processes by _startup_db_lock() — see that
    docstring; on a fresh install this races the same way alembic_upgrade_db()
    did (two workers both see zero Role rows and both insert the same
    defaults, one gets "UNIQUE constraint failed: roles.id").

    @phase active
    """
    with _startup_db_lock():
        known_roles = {r.name: r for r in Role.query.all()}
        for role_cfg in USER_ROLES:
            if role_cfg['name'] in known_roles:
                # Update Previous Roles
                previous_record = known_roles[role_cfg['name']]
                for k, v in role_cfg.items():
                    if k == 'id':  # skip the primary key
                        continue
                    setattr(previous_record, k, v)  # set values from app config
                    previous_record.save()
            else:
                # Create new roles
                Role(**role_cfg).save()

        if not AlembicVersion.query.count():
            AlembicVersion().save()
        if not DisplayOrder.query.count():
            DisplayOrder(id=1).save()
        if not Misc.query.count():
            Misc(id=1, timezone=_host_timezone_name()).save()
        if not AIGlobalSettings.query.count():
            AIGlobalSettings(id=1).save()

        if not GeoSetting.query.count():
            GeoSetting(id=1).save()
        if not SMTP.query.count():
            SMTP(id=1).save()
        if not Dashboard.query.count():
            Dashboard(id=1, name='Default').save()
        if not APIKey.query.count():
            # Optional: Add any default API keys if needed
            pass

        # Populate conversion tables
        for (conv_from, conv_to, equation) in UNIT_CONVERSIONS:
            if not Conversion.query.filter(
                    and_(Conversion.convert_unit_from == conv_from,
                         Conversion.convert_unit_to == conv_to)).count():
                new_conv = Conversion()
                new_conv.protected = True
                new_conv.convert_unit_from = conv_from
                new_conv.convert_unit_to = conv_to
                new_conv.equation = equation
                new_conv.save()
