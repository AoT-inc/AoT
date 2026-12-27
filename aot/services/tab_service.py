# coding=utf-8
"""Provide business logic for the unified tab system across all pages.

@phase active
@stability stable
@dependency Tab, Input, Output, Function, Widget, Trigger, Conditional, PID, CustomController
"""
import uuid
import logging
import os
from typing import List, Optional, Dict, Any
from sqlalchemy import and_
from flask import current_app

from aot.databases.models import Tab, Input, Output, Function, Widget, Trigger, Conditional, PID, CustomController, Camera, CameraDriver, CameraEvent, InputChannel, OutputChannel, FunctionChannel, Actions, ConditionalConditions, DeviceMeasurements, GeoProgram
from aot.aot_flask.extensions import db
from aot.aot_flask.utils.utils_general import delete_entry_with_id
from aot.services.duplication import (
    clone_function_entry,
    clone_input_entry,
    clone_output_entry,
    unique_copy_name,
)

logger = logging.getLogger(__name__)

# 탭을 지원하는 페이지 종류의 정본 어휘. routes_tab.py 의 검증과 AI 도구
# 핸들러(aot_data_tool_service.py) 양쪽이 이 상수를 가져다 쓴다 — 허용값을
# 두 곳에 따로 적으면 한쪽만 늘었을 때 조용히 갈린다.
TAB_PAGE_TYPES = ('dashboard', 'input', 'output', 'function', 'program')


class TabService:
    """Manage tab configuration and state for the web UI.

    @phase active
    @stability stable
    @dependency Tab, Input, Output, Function, Widget, Trigger, Conditional, PID, CustomController
    """

    @staticmethod
    def get_tabs_for_page(page_type: str) -> List[Tab]:
        """Retrieve all tabs for a specific page type, ordered by position."""
        try:
            tabs = Tab.query.filter_by(page_type=page_type).order_by(Tab.position).all()
            return tabs
        except Exception as e:
            logger.error(f"Error getting tabs for page {page_type}: {e}")
            return []

    @staticmethod
    def visible_tabs_for_page(page_type: str, user=None) -> List[Tab]:
        """이 사람에게 **보여줄** 탭만. 조작할 수 없는 탭은 뺀다.

        user: 요청 사용자가 없는 자리(외부 AI 의 실행층 — 화면 연동의 탭 목록)에서
        그 사람을 직접 넘긴다. None 이면 지금 요청의 사용자다.

        정본 설계: `docs/design/access-scope-groups.md`

        ⚠ **이것은 정보 격리가 아니다.** 감추는 것은 장치 **관리 화면**뿐이고,
        그 장치들의 값은 대시보드·지도·`/data_batch` 로 여전히 보인다(A 범위는
        조작만 막는다). 감추는 대상을 넓히는 것은 B 단계의 결정이다.

        그래도 감추는 이유는 UX 다 — 조작할 수 없는 탭을 목록에 두면 눌러 보고
        거부당하는 일이 반복된다. 자원이 늘수록 그 잡음이 커진다.

        ⚠ **`get_tabs_for_page` 를 대신 고치지 말 것.** 그 함수는 삭제 시
        "마지막 탭인가" 판정처럼 **서버가 전체를 알아야 하는 자리**에서도
        쓰인다. 거기서 스코프로 걸러진 목록을 쓰면, 남의 탭이 안 보이는
        사람에게는 자기 탭이 늘 "마지막 탭" 이 되어 삭제가 막힌다.
        """
        tabs = TabService.get_tabs_for_page(page_type)
        try:
            from aot.aot_flask.access import scope
            denied = scope.denied_resource_uuids('tab', user=user)
        except Exception as exc:
            # 판정이 깨져도 화면이 비면 안 된다 — 그때는 전부 보인다(A 범위의
            # 기본값과 같은 방향이다).
            logger.error("[scope] 탭 필터 실패, 전체를 보입니다: %s", exc)
            return tabs
        if not denied:
            return tabs
        return [t for t in tabs if t.unique_id not in denied]

    @staticmethod
    def default_visible_tab(page_type: str) -> Optional[Tab]:
        """보이는 탭 중 첫 번째. 하나도 없으면 None.

        `get_default_tab` 은 position 0 을 돌려주는데 그 탭이 스코프 밖일 수
        있다 — 그대로 쓰면 열자마자 남의 탭으로 보내진다.
        """
        tabs = TabService.visible_tabs_for_page(page_type)
        return tabs[0] if tabs else None

    @staticmethod
    def get_tab_by_id(tab_id: str) -> Optional[Tab]:
        """Retrieve a tab by its unique_id."""
        try:
            return Tab.query.filter_by(unique_id=tab_id).first()
        except Exception as e:
            logger.error(f"Error getting tab {tab_id}: {e}")
            return None

    @staticmethod
    def get_default_tab(page_type: str) -> Optional[Tab]:
        """Return the default tab (position 0) for a page type, creating it if absent."""
        try:
            # Try to get existing default tab
            default_tab = Tab.query.filter_by(page_type=page_type, position=0).first()

            if not default_tab:
                # Create default tab if it doesn't exist
                tab_names = {
                    'dashboard': 'Dashboard',
                    'input': 'Input',
                    'output': 'Output',
                    'function': 'Function',
                    'program': 'Programs'
                }

                default_tab = Tab()
                default_tab.unique_id = str(uuid.uuid4())
                default_tab.name = tab_names.get(page_type, page_type.capitalize())
                default_tab.page_type = page_type
                default_tab.position = 0
                default_tab.save()

                logger.info(f"Created default tab for {page_type}: {default_tab.name}")

            return default_tab
        except Exception as e:
            logger.error(f"Error getting/creating default tab for {page_type}: {e}")
            return None

    @staticmethod
    def get_next_tab_name(page_type: str) -> str:
        """Generate the next sequential tab name for a page type."""
        try:
            existing_tabs = Tab.query.filter_by(page_type=page_type).all()

            if not existing_tabs:
                # First tab
                return page_type.capitalize()

            # Extract numeric suffixes from existing tab names
            base_name = page_type.capitalize()
            numbers = []

            for tab in existing_tabs:
                if tab.name == base_name:
                    numbers.append(1)
                elif tab.name.startswith(base_name + ' '):
                    try:
                        num = int(tab.name[len(base_name) + 1:])
                        numbers.append(num)
                    except ValueError:
                        continue

            if not numbers:
                return f"{base_name} 2"

            next_num = max(numbers) + 1
            return f"{base_name} {next_num}"

        except Exception as e:
            logger.error(f"Error generating next tab name for {page_type}: {e}")
            return f"{page_type.capitalize()} New"

    @staticmethod
    def create_tab(page_type: str, name: Optional[str] = None) -> Optional[Tab]:
        """Create a new tab for a page type with auto-generated name if not provided."""
        try:
            # Get next position
            existing_tabs = Tab.query.filter_by(page_type=page_type).order_by(Tab.position).all()
            if existing_tabs:
                next_position = existing_tabs[-1].position + 1
            else:
                next_position = 0

            # Generate name if not provided
            if not name:
                name = TabService.get_next_tab_name(page_type)

            # Create tab
            new_tab = Tab()
            new_tab.unique_id = str(uuid.uuid4())
            new_tab.name = name
            new_tab.page_type = page_type
            new_tab.position = next_position
            
            # Use db.session directly for better error handling
            db.session.add(new_tab)
            db.session.commit()

            logger.info(f"Created new tab: {name} (page_type={page_type}, position={next_position})")
            return new_tab

        except Exception as e:
            logger.error(f"Error creating tab for {page_type}: {e}")
            import traceback
            logger.error(traceback.format_exc())
            db.session.rollback()
            return None

    @staticmethod
    def rename_tab(tab_id: str, new_name: str) -> bool:
        """Rename a tab identified by unique_id."""
        # 그룹 스코프(A1b) — **탭은 자기 자신이 부여 단위다.**
        # 이름을 바꾸는 것은 부여가 가리키는 대상의 정체를 바꾸는 일이라,
        # 그 탭을 조작할 수 있는 사람만 할 수 있어야 한다.
        from aot.aot_flask.access import scope
        if not scope.can_operate('tab', tab_id):
            logger.warning("[scope] 탭 이름 변경 거부: %s", tab_id)
            return False

        try:
            tab = Tab.query.filter_by(unique_id=tab_id).first()
            if not tab:
                logger.error(f"Tab not found: {tab_id}")
                return False

            old_name = tab.name
            tab.name = new_name
            tab.save()

            logger.info(f"Renamed tab {tab_id}: {old_name} -> {new_name}")
            return True

        except Exception as e:
            logger.error(f"Error renaming tab {tab_id}: {e}")
            db.session.rollback()
            return False

    @staticmethod
    def _blocking_referrers(tab_id: str, page_type: str) -> Optional[str]:
        """탭을 지우면 끊어질 참조가 있으면 그 사연을 문장으로, 없으면 None.

        장치 탭(입력·출력)만 본다. 함수 탭은 자기 자식(동작·조건)을 함께
        지우므로 밖으로 끊어지는 참조가 없고, 대시보드 탭의 위젯은 아무도
        가리키지 않는다.
        """
        from aot.space.device_kind import models_for
        model = models_for(('input', 'output')).get(page_type)
        if model is None:
            return None

        device_ids = [row[0] for row in model.query.filter_by(
            tab_id=tab_id).with_entities(model.unique_id).all() if row[0]]
        if not device_ids:
            return None

        from aot.services.device_references import (
            deletion_blocked_message, find_device_referrers)

        # 같은 탭의 장치는 함께 사라진다 — 서로를 가리키는 것은 막지 않는다.
        referrers = find_device_referrers(device_ids, ignore_ids=device_ids)
        if not referrers:
            return None

        names = {row[0]: row[1] for row in model.query.filter_by(
            tab_id=tab_id).with_entities(model.unique_id, model.name).all()}
        first = next(iter(referrers))
        return deletion_blocked_message(
            names.get(first) or first, referrers[first])

    @staticmethod
    def _existing_names(*models) -> set:
        """주어진 모델들에 이미 쓰이고 있는 이름 전부.

        사본 이름이 겹치지 않게 하려면 **화면에 함께 나오는 범위**를 다
        봐야 한다. 탭 하나만 보면 다른 탭에 같은 이름이 남고, 그 상태가
        바로 사용자가 v11 두 개를 구분하지 못한 상황이다.
        """
        names = set()
        for model in models:
            try:
                names.update(
                    row[0] for row in model.query.with_entities(model.name).all()
                    if row[0])
            except Exception as e:
                logger.error(f"Error collecting names from {model.__name__}: {e}")
        return names

    @staticmethod
    def _first_denied_member(tab_id: str) -> Optional[str]:
        """탭 안 장치 중 **이 사람이 조작할 수 없는** 것의 uuid 하나, 없으면 None.

        탭을 조작할 수 있어도 안의 장치가 자기 부여(`device`)로 따로 좁혀져 있을 수 있다 —
        탭 삭제·복제는 안의 장치를 지우거나 베끼므로 **모든 구성원**을 통과해야 한다.
        부작용(삭제·복제) 전에 부르고, 하나라도 막히면 전체를 거부한다.
        """
        from aot.aot_flask.access import scope
        models = [Input, Output, Function, Trigger, Conditional, PID, CustomController]
        for model in models:
            for row in model.query.filter_by(tab_id=tab_id).with_entities(
                    model.unique_id).all():
                uid = row[0]
                if uid and not scope.can_operate_device(uid):
                    return uid
        return None

    @staticmethod
    def duplicate_tab(source_tab_id: str) -> Optional[Tab]:
        """Duplicate a tab and all its entries with deactivated state."""
        # 그룹 스코프(A1b) — **원본**으로 판정한다. 복제본은 부여가 없는 새 탭
        # (=전원 공개)이 되므로, 원본을 조작할 수 없는 사람이 복제할 수 있으면
        # 복제 한 번으로 남의 장치 사본이 전원에게 열린다.
        from aot.aot_flask.access import scope
        if not scope.can_operate('tab', source_tab_id):
            logger.warning("[scope] 탭 복제 거부: %s", source_tab_id)
            return None
        denied_member = TabService._first_denied_member(source_tab_id)
        if denied_member:
            logger.warning("[scope] 탭 복제 거부 — 구성원 %s 를 조작할 수 없다: %s",
                           denied_member, source_tab_id)
            return None

        try:
            source_tab = Tab.query.filter_by(unique_id=source_tab_id).first()
            if not source_tab:
                logger.error(f"Source tab not found: {source_tab_id}")
                return None

            # Create new tab with sequential name
            new_tab = TabService.create_tab(
                page_type=source_tab.page_type,
                name=None  # Auto-generate sequential name
            )

            if not new_tab:
                return None

            # Duplicate entries based on page type.
            #
            # 여기서 컬럼을 직접 베끼지 않는다 — 전부 `services.duplication`
            # 을 거친다. 예전에는 `setattr` 로 컬럼을 통째로 옮겼는데, 그
            # 경로는 `clone_model` 의 교차참조 거부목록([I10])을 우회해서
            # 사본의 `map_overlay_id`/`map_config_id` 가 **원본의 지도
            # 도형**을 가리켰고, 자식(측정 정의·액션)은 아예 옮기지 않았다.
            # 복제된 시퀀스가 스텝 0개인 껍데기가 된 것이 그 결과다.
            if source_tab.page_type == 'input':
                entries = Input.query.filter_by(tab_id=source_tab_id).all()
                taken = TabService._existing_names(Input)
                for entry in entries:
                    new_name = unique_copy_name(entry.name, taken, style='prefix')
                    taken.add(new_name)
                    clone_input_entry(
                        entry, tab_id=new_tab.unique_id, name=new_name)

                logger.info(f"Duplicated {len(entries)} Input entries to new tab {new_tab.unique_id}")

            elif source_tab.page_type == 'output':
                entries = Output.query.filter_by(tab_id=source_tab_id).all()
                taken = TabService._existing_names(Output)
                for entry in entries:
                    new_name = unique_copy_name(entry.name, taken, style='prefix')
                    taken.add(new_name)
                    clone_output_entry(
                        entry, tab_id=new_tab.unique_id, name=new_name)

                logger.info(f"Duplicated {len(entries)} Output entries to new tab {new_tab.unique_id}")

            elif source_tab.page_type == 'function':
                # 이름은 함수 페이지 **전체**를 놓고 고른다 — 다섯 모델이 한
                # 화면에 섞여 나오므로 모델별로 따로 세면 화면에서는 여전히
                # 같은 이름이 둘 보인다.
                taken = TabService._existing_names(
                    Function, Trigger, Conditional, PID, CustomController)

                for model in (Function, Trigger, Conditional, PID, CustomController):
                    entries = model.query.filter_by(tab_id=source_tab_id).all()
                    for entry in entries:
                        new_name = unique_copy_name(entry.name, taken, style='suffix')
                        taken.add(new_name)
                        clone_function_entry(
                            entry, tab_id=new_tab.unique_id, name=new_name)
                    logger.info(
                        f"Duplicated {len(entries)} {model.__name__} entries "
                        f"to new tab {new_tab.unique_id}")

            elif source_tab.page_type == 'dashboard':
                # For dashboard, widgets can be duplicated separately if needed
                # For now, just create empty tab
                logger.info(f"Created duplicate dashboard tab {new_tab.unique_id}")

            elif source_tab.page_type == 'program':
                # 단순 컬럼 복사가 아니라 `program_io.clone_program()` 을 거친다 —
                # 내장·외부 판정, target_defs/resource_defs 정규화, 버전 초기화
                # 같은 프로그램 고유 규칙이 거기 있다. 여기서 컬럼을 직접 베끼면
                # 그 규칙을 다시 구현하게 되고 언젠가 갈린다.
                from aot.space import program_io

                entries = GeoProgram.query.filter_by(tab_id=source_tab_id).all()
                cloned = 0
                for entry in entries:
                    _result, err = program_io.clone_program(
                        entry.unique_id, {'tab_id': new_tab.unique_id})
                    if err:
                        # 한 건이 막혀도(예: 이름 충돌 없음, 여기선 사실상 항상
                        # 성공하지만 방어적으로) 나머지 탭 복제까지 실패시키지
                        # 않는다 — 사람이 못 옮긴 것만 다시 손보면 된다.
                        logger.error(f"Error cloning program {entry.unique_id} "
                                    f"into tab {new_tab.unique_id}: {err}")
                        continue
                    cloned += 1
                logger.info(f"Cloned {cloned} of {len(entries)} programs to new tab {new_tab.unique_id}")

            db.session.commit()
            return new_tab

        except Exception as e:
            logger.error(f"Error duplicating tab {source_tab_id}: {e}")
            db.session.rollback()
            return None

    @staticmethod
    def delete_tab(tab_id: str) -> Dict[str, Any]:
        """Delete a tab and its associated entries with fail-fast rollback on error."""
        # 그룹 스코프(A1b) — 여기를 빼면 스코프 밖 사람이 **탭을 지워서** 안의
        # 장치를 미지정(=전원 공개)으로 만들 수 있다. 삭제가 곧 부여 해제다.
        from aot.aot_flask.access import scope
        if not scope.can_operate('tab', tab_id):
            return {
                'success': False,
                'message': scope.deny_message(),
                'redirect_tab_id': tab_id
            }
        # 안의 장치 하나라도 조작할 수 없으면 아무것도 지우지 않는다.
        denied_member = TabService._first_denied_member(tab_id)
        if denied_member:
            logger.warning("[scope] 탭 삭제 거부 — 구성원 %s 를 조작할 수 없다: %s",
                           denied_member, tab_id)
            return {
                'success': False,
                'message': scope.deny_message(),
                'redirect_tab_id': tab_id
            }

        try:
            tab = Tab.query.filter_by(unique_id=tab_id).first()
            if not tab:
                return {
                    'success': False,
                    'message': 'Tab not found',
                    'redirect_tab_id': None
                }

            # Check if this is the last tab
            all_tabs = Tab.query.filter_by(page_type=tab.page_type).all()
            if len(all_tabs) <= 1:
                return {
                    'success': False,
                    'message': 'Cannot delete the last tab on this page',
                    'redirect_tab_id': tab_id
                }

            # Find the next tab to redirect to
            redirect_tab = None
            for t in all_tabs:
                if t.unique_id != tab_id:
                    redirect_tab = t
                    break

            page_type = tab.page_type

            # ===== 참조자 확인: 남을 곳이 아직 쓰는 장치는 못 지운다 =====
            # 같은 탭 안의 장치끼리 서로를 가리키는 것(예: 짝 액추에이터가
            # 같은 탭의 열림/닫힘 채널을 쓰는 경우)은 함께 사라지므로
            # 막지 않는다 — 그것까지 막으면 탭을 영영 못 지운다.
            blocked = TabService._blocking_referrers(tab_id, page_type)
            if blocked:
                return {
                    'success': False,
                    'message': blocked,
                    'redirect_tab_id': tab_id
                }

            # ===== PRE-CLEANUP: 기존 고아 장치 정리 =====
            TabService._cleanup_orphans_for_page(page_type)

            # ===== FAIL-FAST DELETION =====
            # 자식 장치 삭제 실패 시 전체 롤백 (고아 방지)
            if page_type == 'input':
                entries = Input.query.filter_by(tab_id=tab_id).all()
                for entry in entries:
                    try:
                        TabService._delete_input_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting Input {entry.unique_id}: {e}")
                        raise  # Fail fast

            elif page_type == 'output':
                entries = Output.query.filter_by(tab_id=tab_id).all()
                for entry in entries:
                    try:
                        TabService._delete_output_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting Output {entry.unique_id}: {e}")
                        raise

            elif page_type == 'function':
                triggers = Trigger.query.filter_by(tab_id=tab_id).all()
                for entry in triggers:
                    try:
                        TabService._delete_trigger_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting Trigger {entry.unique_id}: {e}")
                        raise

                conditionals = Conditional.query.filter_by(tab_id=tab_id).all()
                for entry in conditionals:
                    try:
                        TabService._delete_conditional_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting Conditional {entry.unique_id}: {e}")
                        raise

                pids = PID.query.filter_by(tab_id=tab_id).all()
                for entry in pids:
                    try:
                        TabService._delete_pid_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting PID {entry.unique_id}: {e}")
                        raise

                custom_controllers = CustomController.query.filter_by(tab_id=tab_id).all()
                for entry in custom_controllers:
                    try:
                        TabService._delete_custom_controller_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting CustomController {entry.unique_id}: {e}")
                        raise

                functions = Function.query.filter_by(tab_id=tab_id).all()
                for entry in functions:
                    try:
                        TabService._delete_function_entry(entry.unique_id)
                    except Exception as e:
                        logger.error(f"Error deleting Function {entry.unique_id}: {e}")
                        raise

            elif page_type == 'dashboard':
                widgets = Widget.query.filter_by(tab_id=tab_id).all()
                for widget in widgets:
                    try:
                        widget.delete()
                    except Exception as e:
                        logger.error(f"Error deleting Widget {widget.unique_id}: {e}")
                        raise

            # 'program' 은 의도적으로 분기가 없다 — 프로그램은 다른 구획에서
            # 참조될 수 있어(GeoPlot.program_uuid) 탭과 함께 지우면 그 구획이
            # 고아가 된다. 그래서 삭제하지 않고, 아래 POST-CLEANUP 의 고아
            # 정리(find_orphaned_entries/cleanup_orphaned_entries, TABLE_MAP
            # 에 'program' 등록됨)가 기본 탭으로 재배정한다.

            # 카메라는 페이지 종류와 무관하게 어느 탭에든 속할 수 있다(Camera.tab_id, 설계 §5.5).
            # SQLite 는 FK 연쇄 삭제가 꺼져 있어 DB 에 맡기면 카메라가 없는 탭을 가리킨 채 남고,
            # 그 순간 스코프 판정이 '미지정 = 전원 공개'가 된다(삭제가 곧 부여 해제). 앱 경로로 지운다.
            for cam in Camera.query.filter_by(tab_id=tab_id).all():
                TabService._delete_camera_entry(cam.unique_id)

            # 모든 자식 장치 삭제 성공 → 탭 삭제
            tab.delete()
            db.session.commit()

            logger.info(f"Deleted tab {tab_id} from {page_type}")

            # ===== POST-CLEANUP: 새로 발생한 고아 장치 정리 =====
            TabService._cleanup_orphans_for_page(page_type)

            return {
                'success': True,
                'message': 'Tab deleted successfully',
                'redirect_tab_id': redirect_tab.unique_id if redirect_tab else None
            }

        except Exception as e:
            logger.error(f"Tab deletion failed, rolled back: {e}")
            db.session.rollback()
            return {
                'success': False,
                'message': f'탭 삭제 실패: 장치 삭제 중 오류 발생. 문제 장치를 먼저 확인하세요.',
                'redirect_tab_id': tab_id
            }

    @staticmethod
    def reorder_tabs(tab_ids: List[str]) -> bool:
        """Reorder tabs by updating their position field to match the given list order."""
        try:
            offset = len(tab_ids) + 1000

            tabs = {tab.unique_id: tab for tab in Tab.query.filter(Tab.unique_id.in_(tab_ids)).all()}

            # Phase 1: shift to temporary positions to avoid unique constraint conflicts
            for index, tab_id in enumerate(tab_ids):
                tab = tabs.get(tab_id)
                if tab:
                    tab.position = offset + index
                    db.session.add(tab)
            db.session.flush()

            # Phase 2: set final positions
            for index, tab_id in enumerate(tab_ids):
                tab = tabs.get(tab_id)
                if tab:
                    tab.position = index
                    db.session.add(tab)

            db.session.commit()
            logger.info(f"Reordered {len(tab_ids)} tabs")
            return True

        except Exception as e:
            logger.error(f"Error reordering tabs: {e}")
            db.session.rollback()
            return False

    # ========== Private Helper Methods for Entry Deletion ==========
    
    @staticmethod
    def _delete_input_entry(input_id: str):
        """Delete an Input entry with proper cleanup (deactivation, channels, measurements, etc.)"""
        from aot.aot_flask.utils.utils_input import controller_activate_deactivate
        
        input_dev = Input.query.filter_by(unique_id=input_id).first()
        if not input_dev:
            return
        
        # Deactivate if active
        if input_dev.is_activated:
            messages = {"success": [], "info": [], "warning": [], "error": []}
            controller_activate_deactivate(messages, 'deactivate', 'Input', input_id)
        
        # Delete Actions
        actions = Actions.query.filter_by(function_id=input_id).all()
        for action in actions:
            delete_entry_with_id(Actions, action.unique_id, flash_message=False)
        
        # Delete DeviceMeasurements
        measurements = DeviceMeasurements.query.filter_by(device_id=input_id).all()
        for measurement in measurements:
            delete_entry_with_id(DeviceMeasurements, measurement.unique_id, flash_message=False)
        
        # Delete InputChannels
        channels = InputChannel.query.filter_by(input_id=input_id).all()
        for channel in channels:
            delete_entry_with_id(InputChannel, channel.unique_id, flash_message=False)
        
        # Delete Input
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정
        # 슬롯으로 남는다(위치 마커만 예외). 삭제 경로 17곳이 전부
        # 이 게이트웨이를 지나간다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(input_id)
        delete_entry_with_id(Input, input_id, flash_message=False)

        # Delete map config ONLY if no remaining Input/Output shares it.
        # [P3] 원칙 1 — 지도는 장치의 소유물이 아니다. 장치를 지워도
        # 지도는 남는다. 지도 삭제는 geo/design 에서 명시적으로만.
        
        from aot.utils.code_verification import delete_python_file
        delete_python_file('input', input_id)
    
    @staticmethod
    def _delete_camera_entry(camera_id: str):
        """카메라 삭제: 스트림 정지 → 이벤트·드라이버 행 → 카메라 (utils_camera.camera_delete 와 같은 순서)."""
        from aot.aot_flask.utils.utils_camera import _stop_stream
        CameraEvent.query.filter_by(camera_id=camera_id).delete()
        CameraDriver.query.filter_by(camera_id=camera_id).delete()
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(camera_id)
        Camera.query.filter_by(unique_id=camera_id).delete()
        _stop_stream(camera_id)

    @staticmethod
    def _delete_output_entry(output_id: str):
        """Delete an Output entry with proper cleanup (channels, measurements, etc.)"""
        from aot.aot_flask.utils.utils_output import manipulate_output
        
        output_dev = Output.query.filter_by(unique_id=output_id).first()
        if not output_dev:
            return
        
        # Delete DeviceMeasurements
        measurements = DeviceMeasurements.query.filter_by(device_id=output_id).all()
        for measurement in measurements:
            delete_entry_with_id(DeviceMeasurements, measurement.unique_id, flash_message=False)
        
        # Delete OutputChannels
        channels = OutputChannel.query.filter_by(output_id=output_id).all()
        for channel in channels:
            delete_entry_with_id(OutputChannel, channel.unique_id, flash_message=False)
        
        # Delete Output
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정
        # 슬롯으로 남는다(위치 마커만 예외). 삭제 경로 17곳이 전부
        # 이 게이트웨이를 지나간다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(output_id)
        delete_entry_with_id(Output, output_id, flash_message=False)

        # Delete map config ONLY if no remaining Output (or Input) shares it.
        # Shared map_configs typically back zone/site/facility GeoShapes used
        # across pages; blindly deleting them wipes those shared shapes too.
        # [P3] 원칙 1 — 지도는 장치의 소유물이 아니다. 장치를 지워도
        # 지도는 남는다. 지도 삭제는 geo/design 에서 명시적으로만.
        
        # Notify daemon
        if not current_app.config.get('TESTING', False):
            try:
                manipulate_output('Delete', output_id)
            except Exception as e:
                logger.warning(f"Could not notify daemon about Output deletion {output_id}: {e}")

        # 사용자 코드 파일은 데몬이 이 출력을 놓은 **뒤에** 지운다 — 위
        # manipulate_output('Delete') 가 컨트롤러를 내리며 off 코드를 실행할 수
        # 있어, 그 앞에서 지우면 정지 경로가 깨질 수 있다(utils_output.output_del
        # 과 같은 순서).
        from aot.utils.code_verification import delete_python_file
        delete_python_file('output', output_id)
    
    @staticmethod
    def _delete_trigger_entry(trigger_id: str):
        """Delete a Trigger entry with proper cleanup (deactivation, actions, etc.)"""
        from aot.aot_flask.utils.utils_trigger import trigger_deactivate
        
        trigger = Trigger.query.filter_by(unique_id=trigger_id).first()
        if not trigger:
            return
        
        # Deactivate if active
        if trigger.is_activated:
            trigger_deactivate(trigger_id)
        
        # Delete Actions
        actions = Actions.query.filter_by(function_id=trigger_id).all()
        for action in actions:
            delete_entry_with_id(Actions, action.unique_id, flash_message=False)
        
        # Delete Trigger
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
        # 남는다(위치 마커만 예외). 탭 삭제 연쇄는 예전에 Input/Output 만
        # 도형을 정리하고 나머지 5종은 아무것도 하지 않았다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(trigger_id)
        delete_entry_with_id(Trigger, trigger_id, flash_message=False)
    
    @staticmethod
    def _delete_conditional_entry(conditional_id: str):
        """Delete a Conditional entry with proper cleanup (deactivation, conditions, actions, etc.)"""
        from aot.aot_flask.utils.utils_conditional import conditional_deactivate
        
        conditional = Conditional.query.filter_by(unique_id=conditional_id).first()
        if not conditional:
            return
        
        # Deactivate if active
        if conditional.is_activated:
            conditional_deactivate(conditional_id)
        
        # Delete ConditionalConditions
        conditions = ConditionalConditions.query.filter_by(conditional_id=conditional_id).all()
        for condition in conditions:
            delete_entry_with_id(ConditionalConditions, condition.unique_id, flash_message=False)
        
        # Delete Actions
        actions = Actions.query.filter_by(function_id=conditional_id).all()
        for action in actions:
            delete_entry_with_id(Actions, action.unique_id, flash_message=False)
        
        # Delete Conditional
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
        # 남는다(위치 마커만 예외). 탭 삭제 연쇄는 예전에 Input/Output 만
        # 도형을 정리하고 나머지 5종은 아무것도 하지 않았다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(conditional_id)
        delete_entry_with_id(Conditional, conditional_id, flash_message=False)
        
        from aot.utils.code_verification import delete_python_file
        delete_python_file('conditional', conditional_id)
    
    @staticmethod
    def _delete_pid_entry(pid_id: str):
        """Delete a PID entry with proper cleanup (deactivation, measurements, etc.)"""
        from aot.aot_flask.utils.utils_pid import pid_deactivate
        
        pid = PID.query.filter_by(unique_id=pid_id).first()
        if not pid:
            return
        
        # Deactivate if active
        if pid.is_activated:
            pid_deactivate(pid_id)
        
        # Delete DeviceMeasurements
        measurements = DeviceMeasurements.query.filter_by(device_id=pid_id).all()
        for measurement in measurements:
            delete_entry_with_id(DeviceMeasurements, measurement.unique_id, flash_message=False)
        
        # Delete PID
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
        # 남는다(위치 마커만 예외). 탭 삭제 연쇄는 예전에 Input/Output 만
        # 도형을 정리하고 나머지 5종은 아무것도 하지 않았다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(pid_id)
        delete_entry_with_id(PID, pid_id, flash_message=False)
    
    @staticmethod
    def _delete_custom_controller_entry(controller_id: str):
        """Delete a CustomController entry with proper cleanup (deactivation, channels, measurements, etc.)"""
        from aot.aot_flask.utils.utils_controller import controller_deactivate
        
        controller = CustomController.query.filter_by(unique_id=controller_id).first()
        if not controller:
            return
        
        # Deactivate if active
        if controller.is_activated:
            controller_deactivate(controller_id)

        # Matter 장치는 AoT Fabric 도 장치에서 뺀다(utils_controller.controller_del
        # 과 같은 훅). 탭 삭제 연쇄에는 메시지를 돌려줄 곳이 없어 로그로만 남긴다.
        if controller.device == 'device_matter_node':
            from aot.aot_flask.utils.utils_matter import on_device_delete
            notes = {'warning': []}
            on_device_delete(controller, notes)
            for note in notes['warning']:
                logger.warning("Matter device %s: %s", controller_id, note)
        
        # Delete DeviceMeasurements
        measurements = DeviceMeasurements.query.filter_by(device_id=controller_id).all()
        for measurement in measurements:
            delete_entry_with_id(DeviceMeasurements, measurement.unique_id, flash_message=False)
        
        # Delete FunctionChannels
        channels = FunctionChannel.query.filter_by(function_id=controller_id).all()
        for channel in channels:
            delete_entry_with_id(FunctionChannel, channel.unique_id, flash_message=False)
        
        # Delete CustomController
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
        # 남는다(위치 마커만 예외). 탭 삭제 연쇄는 예전에 Input/Output 만
        # 도형을 정리하고 나머지 5종은 아무것도 하지 않았다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(controller_id)
        delete_entry_with_id(CustomController, controller_id, flash_message=False)

        # Delete map config ONLY if no remaining device shares it.
        # [P3] 원칙 1 — 지도는 장치의 소유물이 아니다. 장치를 지워도
        # 지도는 남는다. 지도 삭제는 geo/design 에서 명시적으로만.
        
        from aot.utils.code_verification import delete_python_file
        delete_python_file('conditional', controller_id)
    
    @staticmethod
    def _delete_function_entry(function_id: str):
        """Delete a Function entry with proper cleanup"""
        function = Function.query.filter_by(unique_id=function_id).first()
        if not function:
            return
        
        # Delete Function
        # [Phase C] 장치가 사라지면 바인딩을 끝낸다 — 도형은 미배정 슬롯으로
        # 남는다(위치 마커만 예외). 탭 삭제 연쇄는 예전에 Input/Output 만
        # 도형을 정리하고 나머지 5종은 아무것도 하지 않았다.
        from aot.space.device_binding import end_all_for_device
        end_all_for_device(function_id)
        delete_entry_with_id(Function, function_id, flash_message=False)

    # ========== Orphan Detection & Cleanup Methods ==========

    @staticmethod
    def find_orphaned_entries() -> Dict[str, list]:
        """Find entries whose tab_id references a non-existent tab."""
        valid_tab_ids = {tab.unique_id for tab in Tab.query.all()}
        valid_tab_ids.add(None)  # NULL is valid (legacy entries)

        # NOTE: Widget is intentionally excluded. Widget.tab_id references the
        # Dashboard model's unique_id, not the Tab model. Treating widgets as
        # orphans by Tab membership reassigned them to a Tab id, breaking the
        # Dashboard->Widget link and making dashboards appear empty.
        from aot.space.device_kind import models_for
        TABLE_MAP = {
            **models_for(('input', 'output', 'trigger', 'conditional', 'pid',
                          'custom_controller', 'function')),
            # program 은 다른 종류와 다르다 — 탭 삭제가 이 종류를 지우지
            # 않는다(delete_tab 의 page_type 분기에 'program' 이 없다).
            # 그래서 탭이 지워지면 소속 프로그램은 항상 '고아'가 되고, 이
            # 정리 메커니즘이 유일하게 기본 탭으로 재배정하는 경로다.
            'program': GeoProgram,
        }

        orphans = {}
        for entry_type, Model in TABLE_MAP.items():
            orphan_ids = []
            for entry in Model.query.all():
                if hasattr(entry, 'tab_id') and entry.tab_id not in valid_tab_ids:
                    orphan_ids.append(entry.unique_id)
            if orphan_ids:
                orphans[entry_type] = orphan_ids

        if orphans:
            total = sum(len(ids) for ids in orphans.values())
            logger.warning(f"Found {total} orphaned entries: {orphans}")

        return orphans

    @staticmethod
    def cleanup_orphaned_entries(orphans: Dict[str, list]) -> int:
        """Reassign orphaned entries to their page's default tab to preserve data.

        Note: Does NOT commit. The caller's transaction owns the commit so that
        a rollback in the caller also rolls back the reassignments. Previously
        this committed independently, which leaked partial changes when the
        parent tab-delete failed.
        """
        # Widget excluded — see find_orphaned_entries note. Widget.tab_id
        # references Dashboard.unique_id, not Tab.unique_id.
        PAGE_MAP = {
            'input': 'input',
            'output': 'output',
            'trigger': 'function',
            'conditional': 'function',
            'pid': 'function',
            'custom_controller': 'function',
            'function': 'function',
            'program': 'program',
        }
        from aot.space.device_kind import models_for
        MODEL_MAP = {
            **models_for(('input', 'output', 'trigger', 'conditional', 'pid',
                          'custom_controller', 'function')),
            'program': GeoProgram,
        }

        reassigned = 0
        for entry_type, entry_ids in orphans.items():
            page_type = PAGE_MAP.get(entry_type)
            Model = MODEL_MAP.get(entry_type)
            if not page_type or not Model:
                continue

            default_tab = TabService.get_default_tab(page_type)
            if not default_tab:
                logger.error(f"Orphan cleanup: no default tab for page_type={page_type}")
                continue

            for entry_id in entry_ids:
                entry = Model.query.filter_by(unique_id=entry_id).first()
                if entry:
                    old_tab = entry.tab_id
                    entry.tab_id = default_tab.unique_id
                    entry.save()
                    reassigned += 1
                    logger.debug(
                        f"Reassigned {entry_type} {entry_id}: "
                        f"{old_tab} → {default_tab.unique_id}"
                    )

        if reassigned:
            logger.info(f"Orphan cleanup: reassigned {reassigned} entries to default tabs (pending commit)")

        return reassigned

    @staticmethod
    def _cleanup_orphans_for_page(page_type: str):
        """
        Silently scan and reassign orphan entries.
        Called automatically during tab create/delete operations.
        Failures are logged at DEBUG level to avoid noise.
        """
        try:
            orphans = TabService.find_orphaned_entries()
            if orphans:
                TabService.cleanup_orphaned_entries(orphans)
        except Exception as e:
            logger.error(f"Orphan cleanup failed: {e}", exc_info=True)

