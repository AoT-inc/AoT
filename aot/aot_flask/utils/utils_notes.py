# -*- coding: utf-8 -*-
import csv
import glob
import io
import logging
import os
import shutil
import socket
import time
import uuid
import zipfile
from datetime import datetime
from PIL import Image
import pillow_heif

# Register HEIF opener for Pillow
pillow_heif.register_heif_opener()

from flask import flash, request
from flask import url_for
from flask_login import current_user
from flask_babel import gettext
from werkzeug.utils import secure_filename
from sqlalchemy import or_

from aot.config import INSTALL_DIRECTORY
from aot.config import PATH_NOTE_ATTACHMENTS
from aot.config_translations import TRANSLATIONS
from aot.databases import set_uuid
from aot.databases.models import NoteTags
from aot.databases.models import Notes
from aot.aot_flask.extensions import db
from aot.aot_flask.utils.utils_general import delete_entry_with_id
from aot.aot_flask.utils.utils_general import flash_success_errors
from aot.utils.system_pi import assure_path_exists
from aot.utils.timekit import FARM, to_tz
from aot.utils.timekit import naive_utc, utc_now, wall_to_utc

logger = logging.getLogger(__name__)

def process_note_attachment(file_storage, note_unique_id):
    """
    Process uploaded note attachment:
    1. Secure filename
    2. Convert HEIC to JPG
    3. Resize images > 1920px (maintain aspect ratio)
    4. Handle animated GIFs (preserve original)
    """
    filename = secure_filename(file_storage.filename)
    name, ext = os.path.splitext(filename)
    ext_lower = ext.lower()
    
    # Determine save filename (HEIC -> JPG)
    if ext_lower in ['.heic', '.heif']:
        save_filename = "{pre}_{name}.jpg".format(pre=note_unique_id, name=name)
        is_heic = True
    else:
        save_filename = "{pre}_{name}".format(pre=note_unique_id, name=filename)
        is_heic = False
        
    save_path = os.path.join(PATH_NOTE_ATTACHMENTS, save_filename)
    
    try:
        # Attempt to open as image
        image = Image.open(file_storage)
        
        # Check for animated GIF - save original to preserve animation
        if getattr(image, "is_animated", False):
            file_storage.seek(0)
            file_storage.save(save_path)
            return save_filename

        # Image Processing needed if:
        # 1. It's HEIC (needs conversion)
        # 2. It's too large (needs resizing)
        
        max_dimension = 1920
        width, height = image.size
        needs_resize = width > max_dimension or height > max_dimension
        
        if is_heic or needs_resize:
            # Convert to RGB if needed (required for JPG)
            if image.mode != 'RGB':
                image = image.convert('RGB')
                
            if needs_resize:
                ratio = min(max_dimension / width, max_dimension / height)
                new_size = (int(width * ratio), int(height * ratio))
                image = image.resize(new_size, Image.Resampling.LANCZOS)
            
            # Save processed image
            # Force JPG for HEIC, otherwise try to keep original format or default to JPEG
            if is_heic:
                image.save(save_path, "JPEG", quality=85)
            else:
                # If original format is available, use it, else generic save
                save_format = image.format if image.format else "JPEG"
                image.save(save_path, format=save_format, quality=85)
        else:
            # No processing needed, save original stream
            file_storage.seek(0)
            file_storage.save(save_path)
            
    except Exception as e:
        # Not an image or error during processing -> Save original file
        # logger.debug(f"File {filename} is not an image or processing failed: {e}")
        file_storage.seek(0)
        file_storage.save(save_path)
        
    return save_filename

#
# Tags
#

def tag_add(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=TRANSLATIONS['tag']['title'])
    error = []

    disallowed_tag_names = ['device_id', 'unit', 'channel']

    if not form.tag_name.data:
        error.append("Tag name is empty")
    if ' ' in form.tag_name.data:
        error.append("Tag name cannot contain spaces")
    elif form.tag_name.data in disallowed_tag_names:
        error.append("Tag name cannot be from this list: {}".format(disallowed_tag_names))

    if NoteTags.query.filter(NoteTags.name == form.tag_name.data).count():
        error.append("Tag already exists")

    if not error:
        new_tag = NoteTags()
        new_tag.name = form.tag_name.data
        new_tag.save()

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def _tag_scope_denial(tag, tool):
    """태그 이름을 바꿔도 되는가 — 그 태그가 달린 **모든** 노트의 대상에 쓸 수
    있어야 한다. 아니면 거부 문구.

    태그는 노트가 아니라 공용 어휘라서 이름을 바꾸면 그 태그를 단 모든 노트의
    표시가 함께 바뀐다(다른 그룹의 구역 노트까지). 그래서 노트 고치기와 같은
    그룹 스코프 판정(`write_scope`)을 **그 태그를 쓰는 모든 대상**에 건다. 대상
    없는 노트만 쓰는 태그와 그룹을 쓰지 않는 설치·모든 그룹 접근 역할은 그대로
    통과한다. 태그 지우기는 노트가 하나라도 쓰면 어차피 거부되므로(쓰는 노트가
    없으면 영향받는 대상도 없다) 역할 판정만으로 충분하다. 설계 §6-2a.
    """
    from aot.aot_flask.access import write_scope
    targets = set()
    rows = Notes.query.filter(Notes.tags.ilike("%{0}%".format(tag.unique_id))).all()
    for note in rows:
        ids = [t.strip() for t in (note.tags or '').split(',')]
        target = (note.target_id or '').strip()
        if tag.unique_id in ids and target:
            targets.add(target)
    for target in sorted(targets):
        denied = write_scope.current_user_denial(target, tool=tool)
        if denied:
            return denied
    return None


def tag_rename(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['rename']['title'],
        controller=TRANSLATIONS['tag']['title'])
    error = []

    mod_tag = NoteTags.query.filter(NoteTags.unique_id == form.tag_unique_id.data).first()

    if mod_tag is None:
        error.append("Tag not found")
    if not form.rename.data:
        error.append("Tag name is empty")
    if ' ' in form.rename.data:
        error.append("Tag name cannot contain spaces")

    if NoteTags.query.filter(NoteTags.name == form.rename.data).count():
        error.append("Tag already exists")

    if not error:
        denied = _tag_scope_denial(mod_tag, 'rename_note_tag')
        if denied:
            error.append(denied)

    if not error:
        mod_tag.name = form.rename.data
        db.session.commit()

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def tag_del(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['tag']['title'])
    error = []

    if Notes.query.filter(Notes.tags.ilike("%{0}%".format(form.tag_unique_id.data))).first():
        error.append("Cannot delete tag because it's currently assicuated with at least one note")

    if not error:
        delete_entry_with_id(NoteTags, form.tag_unique_id.data)

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


#
# Notes
#

def ensure_target_tag(tags_csv, target_id):
    """노트에 **대상 자신의 태그**를 보장한다 → 태그 id 들의 CSV.

    노트 페이지는 태그로 묶고 태그로 찾는다(`note_item.html` 의 `#태그` 칩).
    대상이 있는 노트에 그 대상의 태그가 없으면 목록에 **'태그 없음'** 으로 뜨고
    어느 묶음에도 들어가지 않는다 — 만든 사람은 그 구획을 보면서 적었는데
    나중에 그 구획에서 찾을 수 없다.

    ⚠ **클라이언트가 보내 주기를 기대하지 않는다.** 지도 위젯의 작성기는
    `widget` + 대상 이름을 실어 보내지만 AI 도구(`create_note`)와 서버 경로는
    안 보낸다 — 실측으로 구획 노트 넷이 태그 없이 남아 있었다(2026-08-24).
    규칙을 서버 한 곳에 두면 새 작성 경로가 생겨도 따라온다.

    이름은 종류를 가리지 않고 한 리졸버로 찾는다(도형·구획·시설·장치). 이름을
    못 찾으면 **아무것도 하지 않는다** — uuid 를 태그로 만들면 사람이 못 읽는
    칩이 목록에 쌓이고, 그것은 태그가 없는 것보다 나쁘다.
    """
    ids = [t.strip() for t in (tags_csv or '').split(',') if t.strip()]
    if not target_id:
        return ','.join(ids)

    from aot.aot_flask.routes_notes_api import _display_name_for_target
    name = (_display_name_for_target(target_id) or '').strip()
    if not name:
        return ','.join(ids)

    tag = NoteTags.query.filter_by(name=name).first()
    if tag is None:
        tag = NoteTags()
        tag.unique_id = set_uuid()
        tag.name = name
        db.session.add(tag)
        db.session.flush()
    if tag.unique_id not in ids:
        ids.append(tag.unique_id)
    return ','.join(ids)


def _note_scope_denied(note, action, tool):
    """노트 편집 화면의 그룹 스코프 — 그 노트가 붙은 대상에 로그인한 사람이
    쓸 수 없으면 오류를 띄우고 True.

    노트 API(`routes_notes_api`)·AI·MCP 와 같은 판정(`write_scope`, 설계
    §6-2a)이다. 구역·시설 외곽선 같은 지도 도형은 담은 시설, 없으면 지도로
    판정한다. 대상 없는 노트와 그룹을 쓰지 않는 설치는 그대로 통과한다.
    """
    target_id = getattr(note, 'target_id', None) if note is not None else None
    if not isinstance(target_id, str) or not target_id.strip():
        return False
    from aot.aot_flask.access import write_scope
    denied = write_scope.current_user_denial(target_id.strip(), tool=tool)
    if not denied:
        return False
    flash_success_errors([denied], action, url_for('routes_page.page_notes'))
    return True


def note_add(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['add']['title'],
        controller=TRANSLATIONS['note']['title'])
    error = []
    list_tags = []

    new_note = Notes()
    # Always assign a unique_id at the start to ensure consistency
    new_note.unique_id = set_uuid()
    if current_user.is_authenticated:
        new_note.user_id = current_user.id

    # Relaxed validation: Name and tags are optional. Only note or files are required.
    if not form.note.data and not form.files.data:
        error.append("Note or attachment must be present")

    try:
        for each_tag in form.note_tags.data:
            # Try to find by unique_id first
            check_tag = NoteTags.query.filter(or_(
                NoteTags.unique_id == each_tag,
                NoteTags.name == each_tag
            )).first()
            
            if check_tag:
                list_tags.append(check_tag.unique_id)
            elif each_tag.strip():
                # Auto-create if it looks like a new tag name (not a UUID)
                # and doesn't exist yet as a name
                new_t = NoteTags(name=each_tag.strip())
                db.session.add(new_t)
                db.session.flush() # Get unique_id
                list_tags.append(new_t.unique_id)
        
        new_note.tags = ",".join(list_tags)
    except Exception as msg:
        error.append("Invalid tag format: {}".format(msg))

    if form.enter_custom_date_time.data:
        try:
            if form.date_time.data:
                new_note.date_time = datetime_time_to_utc(form.date_time.data)
            else:
                # Fallback if parsing failed but checkbox was checked
                new_note.date_time = naive_utc(utc_now())
        except Exception as msg:
            error.append("Error while parsing date/time: {}".format(msg))

    if form.files.data:
        assure_path_exists(PATH_NOTE_ATTACHMENTS)
        filename_list = []
        # Ensure we iterate over file objects (handled by MultipleFileField)
        for each_file in form.files.data:
            if not hasattr(each_file, 'filename') or not each_file.filename:
                continue
            
            saved_filename = process_note_attachment(each_file, new_note.unique_id)
            filename_list.append(saved_filename)
        
        if filename_list:
            new_note.files = ",".join(filename_list)

    if not error:
        # [Smart Subject] If name is generic or empty, extract from note body
        # Now handles "Quick Note" as well (common from widget)
        final_name = form.name.data.strip() if form.name.data else ""
        generic_titles = [_("New Note"), "Quick Note"]
        if not final_name or any(gt in final_name for gt in generic_titles):
            body = form.note.data.strip() if form.note.data else ""
            if body:
                first_line = body.split('\n')[0].strip()
                if len(first_line) > 50:
                    first_line = first_line[:47] + "..."
                if first_line:
                    final_name = first_line
                elif not final_name:
                    final_name = _("New Note")
            elif not final_name:
                final_name = _("New Note")
        
        new_note.name = final_name
        new_note.note = form.note.data.strip() if form.note.data else ""
        new_note.save()

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def note_mod(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['modify']['title'],
        controller=TRANSLATIONS['note']['title'])
    error = []
    list_tags = []

    mod_note = Notes.query.filter(
        Notes.unique_id == form.note_unique_id.data).first()
    if _note_scope_denied(mod_note, action, 'update_note'):
        return

    # Relaxed validation for modifications
    if not form.note.data and not form.files.data and not mod_note.files:
        error.append("Note content or files cannot be entirely empty")

    try:
        for each_tag in form.note_tags.data:
            check_tag = NoteTags.query.filter(or_(
                NoteTags.unique_id == each_tag,
                NoteTags.name == each_tag
            )).first()
            
            if check_tag:
                list_tags.append(check_tag.unique_id)
            elif each_tag.strip():
                # Auto-create new tag
                new_t = NoteTags(name=each_tag.strip())
                db.session.add(new_t)
                db.session.flush()
                list_tags.append(new_t.unique_id)
    except Exception as msg:
        error.append("Invalid tag format: {}".format(msg))

    # [Fix] Date/Time parsing issue:
    # WTF-Form's date_time field might return None if format doesn't match exactly.
    # We try to parse the raw string from request.form as a fallback.
    # [Fix] Date/Time parsing issue:
    raw_date_time = request.form.get('date_time')
    if raw_date_time:
        raw_date_time = raw_date_time.strip()
        dt_obj = None
        formats_to_try = ['%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M']
        
        for fmt in formats_to_try:
            try:
                dt_obj = datetime.strptime(raw_date_time, fmt)
                # If parsed successfully, adding seconds if missing for UI consistency could be handled,
                # but backend just needs a datetime object.
                break
            except ValueError:
                continue
        
        if dt_obj:
            try:
                # 장소 노트는 그 장소의 시계로 읽는다(칸도 그 시계로 채웠다).
                mod_note.date_time = datetime_time_to_utc(dt_obj, mod_note.target_id)
            except Exception as e:
                 logger.error(f"Date time conversion error: {e}")
                 error.append(f"Error converting date/time: {e}")
        else:
             # All formats failed
             logger.error(f"Date time parse error for note {mod_note.id}: {raw_date_time}")
             error.append("Invalid date format. Use YYYY-MM-DD HH:MM:SS")
    elif form.date_time.data:
         # Fallback to form data if raw string was somehow missing but object exists (rare)
         try:
            mod_note.date_time = datetime_time_to_utc(form.date_time.data, mod_note.target_id)
         except Exception:
            error.append("Error while parsing date/time object")

    if form.files.data:
        assure_path_exists(PATH_NOTE_ATTACHMENTS)
        filename_list = mod_note.files.split(",") if mod_note.files else []
        
        for each_file in form.files.data:
            if not hasattr(each_file, 'filename') or not each_file.filename:
                continue

            saved_filename = process_note_attachment(each_file, mod_note.unique_id)
            filename_list.append(saved_filename)
        
        if filename_list:
            mod_note.files = ",".join(filename_list)

    if not error:
        # [Phase 3] Handle Deleted Files
        deleted_files_str = request.form.get('deleted_files', '')
        if deleted_files_str:
            deleted_list = deleted_files_str.split(',')
            current_files = mod_note.files.split(',') if mod_note.files else []
            updated_files = []
            
            for f in current_files:
                if f in deleted_list:
                    # Physically delete the file
                    file_path = os.path.join(PATH_NOTE_ATTACHMENTS, f)
                    if os.path.isfile(file_path):
                        try:
                            os.remove(file_path)
                        except Exception as e:
                            logger.error(f"Failed to delete file {file_path}: {e}")
                else:
                    updated_files.append(f)
            
            mod_note.files = ",".join(updated_files) if updated_files else None
            from aot.utils import media_caption
            media_caption.forget([media_caption.note_ref(mod_note.unique_id, f)
                                  for f in current_files if f in deleted_list])

        # [Smart Subject] Apply to modifications if title is empty or generic
        final_name = form.name.data.strip() if form.name.data else ""
        generic_titles = ["새 노트", "Quick Note"]
        if not final_name or any(gt in final_name for gt in generic_titles):
            body = form.note.data.strip() if form.note.data else ""
            if body:
                first_line = body.split('\n')[0].strip()
                if len(first_line) > 50:
                    first_line = first_line[:47] + "..."
                if first_line:
                    final_name = first_line
                elif not final_name:
                    final_name = "새 노트"
            elif not final_name:
                final_name = "새 노트"

        mod_note.name = final_name
        mod_note.tags = ",".join(list_tags)
        mod_note.note = form.note.data.strip() if form.note.data else ""
        db.session.commit()

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def file_rename(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['rename']['title'],
        controller=gettext("File"))
    error = []

    if not form.note_unique_id.data:
        error.append("Unique id is empty")
    if not form.note_unique_id.data:
        error.append("New file name cannot be blank")

    mod_note = Notes.query.filter(
        Notes.unique_id == form.note_unique_id.data).first()
    if _note_scope_denied(mod_note, action, 'update_note'):
        return
    files_list = mod_note.files.split(",")

    new_file_name = "{id}_{name}".format(
        id=form.note_unique_id.data,
        name=form.rename_name.data)

    if form.file_selected.data in files_list:
        # Replace old name with new name
        files_list[files_list.index(form.file_selected.data)] = new_file_name
    else:
        error.append("File not foun din note")

    if mod_note.files:
        try:
            full_file_path = os.path.join(
                PATH_NOTE_ATTACHMENTS, form.file_selected.data)
            new_file_path = os.path.join(PATH_NOTE_ATTACHMENTS, new_file_name)
            os.rename(full_file_path, new_file_path)
        except Exception:
            error.append("Could not remove file from filesystem")

    if not error:
        mod_note.files = ",".join(files_list)
        db.session.commit()
        from aot.utils import media_caption
        media_caption.move(media_caption.note_ref(mod_note.unique_id, form.file_selected.data),
                           media_caption.note_ref(mod_note.unique_id, new_file_name))

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def file_del(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=gettext("File"))
    error = []

    if not form.note_unique_id.data:
        error.append("Unique id is empty")

    mod_note = Notes.query.filter(
        Notes.unique_id == form.note_unique_id.data).first()
    if _note_scope_denied(mod_note, action, 'update_note'):
        return
    files_list = mod_note.files.split(",")

    if form.file_selected.data in files_list:
        try:
            files_list.remove(form.file_selected.data)
        except Exception as e:
            error.append(
                "Could not remove file from note: {}".format(e))

    if mod_note.files:
        try:
            full_file_path = os.path.join(PATH_NOTE_ATTACHMENTS, form.file_selected.data)
            os.remove(full_file_path)
        except Exception as e:
            error.append(
                "Could not remove file from filesystem: {}".format(e))

    if not error:
        mod_note.files = ",".join(files_list)
        db.session.commit()
        from aot.utils import media_caption
        media_caption.forget([media_caption.note_ref(mod_note.unique_id, form.file_selected.data)])

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def note_del(form):
    action = '{action} {controller}'.format(
        action=TRANSLATIONS['delete']['title'],
        controller=TRANSLATIONS['note']['title'])
    error = []

    if not form.note_unique_id.data:
        error.append("Unique id is empty")

    note = Notes.query.filter(
        Notes.unique_id == form.note_unique_id.data).first()
    if _note_scope_denied(note, action, 'delete_note'):
        return

    if note.files:
        delete_string = "{dir}/{id}*".format(
            dir=PATH_NOTE_ATTACHMENTS, id=form.note_unique_id.data)
        for filename in glob.glob(delete_string):
            os.remove(filename)

    if not error:
        # 링크를 함께 걷는다 — 노트가 없으면 링크는 아무 데서도 안 읽히는 채
        # DB 에 영원히 남는다(note_links.drop_for_note 주석). 예정은 남긴다.
        try:
            from aot.aot_flask import note_links
            note_links.drop_for_note(form.note_unique_id.data)
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("note_del: 예정 링크 정리 실패")
        delete_entry_with_id(Notes, form.note_unique_id.data)
        from aot.utils import media_caption
        media_caption.forget_note(form.note_unique_id.data)

    flash_success_errors(error, action, url_for('routes_page.page_notes'))


def notes_filter(error, form):
    notes = Notes.query

    if form.filter_tags.data:
        target_tags = []
        for each_tag_name in form.filter_tags.data.split(','):
            clean_name = each_tag_name.strip()
            if not clean_name:
                continue
            tag = NoteTags.query.filter(NoteTags.name == clean_name).first()
            if tag:
                target_tags.append(tag)
            else:
                target_tags.append({'name': clean_name, 'unique_id': None})

        tag_conditions = []
        for each_tag in target_tags:
            # Handle both dictionary (fallback) and NoteTags object
            tag_name = each_tag['name'] if isinstance(each_tag, dict) else each_tag.name
            tag_id = each_tag['unique_id'] if isinstance(each_tag, dict) else each_tag.unique_id
            
            # Helper to add 4-way matching for exact CSV item (prevents partial matches like 'widget' matching 'my_widget')
            def add_csv_match_conditions(conditions, val):
                if not val: return
                conditions.append(Notes.tags == val)
                conditions.append(Notes.tags.ilike('{0},%'.format(val)))
                conditions.append(Notes.tags.ilike('%,{0},%'.format(val)))
                conditions.append(Notes.tags.ilike('%,{0}'.format(val)))

            # Add conditions for Name
            add_csv_match_conditions(tag_conditions, tag_name)
            
            # Add conditions for ID (if exists)
            if tag_id:
                add_csv_match_conditions(tag_conditions, tag_id)
        
        if tag_conditions:
            notes = notes.filter(or_(*tag_conditions))

    if form.filter_notes.data:
        if '*' in form.filter_notes.data or '_' in form.filter_notes.data:
            looking_for = form.filter_notes.data.replace('_', '__') \
                .replace('*', '%') \
                .replace('?', '_')
        else:
            looking_for = '%{0}%'.format(form.filter_notes.data)
        notes = notes.filter(Notes.note.ilike(looking_for))

    if form.sort_direction.data == 'desc':
        if form.sort_by.data == 'id':
            notes = notes.order_by(Notes.id.desc())
        elif form.sort_by.data == 'name':
            notes = notes.order_by(Notes.name.desc())
        elif form.sort_by.data == 'date':
            notes = notes.order_by(Notes.date_time.desc())
        elif form.sort_by.data == 'tag':
            notes = notes.order_by(Notes.tags.desc())
        elif form.sort_by.data == 'file':
            notes = notes.order_by(Notes.files.desc())
        elif form.sort_by.data == 'note':
            notes = notes.order_by(Notes.note.desc())
    elif form.sort_direction.data == 'asc':
        if form.sort_by.data == 'id':
            notes = notes.order_by(Notes.id.asc())
        elif form.sort_by.data == 'name':
            notes = notes.order_by(Notes.name.asc())
        elif form.sort_by.data == 'date':
            notes = notes.order_by(Notes.date_time.asc())
        elif form.sort_by.data == 'tag':
            notes = notes.order_by(Notes.tags.asc())
        elif form.sort_by.data == 'file':
            notes = notes.order_by(Notes.files.asc())
        elif form.sort_by.data == 'note':
            notes = notes.order_by(Notes.note.asc())

    return error, notes


def show_notes(form):
    error = []
    error, notes = notes_filter(error, form)

    for each_error in error:
        flash(gettext('Error: %(err)s', err=each_error), 'error')

    if not error:
        return notes


def export_notes(form):
    """
    Convert note table entries to CSV file, then zip CSV file and note attachments
    :param form: wtforms form object
    :return:
    """
    error = []
    attach_files = []

    error, notes = notes_filter(error, form)

    if notes.count() == 0:
        error.append("Cannot Export Notes: No notes were found with the current search filters.")

    date_time_now = to_tz(utc_now(), FARM).strftime("%Y-%m-%d--%H-%M-%S")
    file_name = '{time}_{host}_notes_exported.csv'.format(time=date_time_now, host=socket.gethostname())
    full_path_csv = os.path.join('/var/tmp/', file_name)

    with open(full_path_csv, mode='w') as csv_file:
        cw = csv.writer(csv_file, delimiter=',', quotechar='"', quoting=csv.QUOTE_MINIMAL)
        cw.writerow(['ID', 'UUID', 'Time', 'Name', 'Note', 'Tags', 'Files'])
        for each_note in notes:
            tags = {}
            list_tag_id_names = []
            if each_note.tags:
                for each_tag_id in each_note.tags.split(','):
                    tag_obj = NoteTags.query.filter(
                        NoteTags.unique_id == each_tag_id).first()
                    if tag_obj:
                         tag_name = tag_obj.name
                         tags[each_tag_id] = tag_name
                         list_tag_id_names.append('{},{}'.format(each_tag_id, tag_name))

            cw.writerow([each_note.id,
                         each_note.unique_id,
                         # 오프셋을 붙인다 — 파일은 다른 시간대의 사람이 열고
                         # 가져온다. 가져오기(csv_time_to_utc)가 오프셋을 따른다.
                         to_tz(each_note.date_time, FARM).strftime("%Y-%m-%d %H:%M:%S%z"),
                         each_note.name,
                         each_note.note,
                         ';'.join(list_tag_id_names),
                         each_note.files])
            if each_note.files:
                attach_files.append(each_note.files.split(','))

    # Zip csv file and attachments
    data = io.BytesIO()
    with zipfile.ZipFile(data, mode='w') as z:
        z.write(full_path_csv, file_name)
        for each_file_set in attach_files:
            for each_file in each_file_set:
                path_attachment = os.path.join(PATH_NOTE_ATTACHMENTS, each_file)
                if os.path.isfile(path_attachment):
                    z.write(path_attachment, os.path.join('/attachments', each_file))
                else:
                    try:
                         # Log warning or inform user? For now just skip to prevent crash
                         logger.warning(f"Skipping missing attachment: {path_attachment}")
                    except Exception:
                         pass
    data.seek(0)

    os.remove(full_path_csv)

    if not error:
        return notes, data
    else:
        for each_error in error:
            flash('{}'.format(each_error), 'error')
        return notes, None


def import_notes(form):
    """
    Receive a zip file containing a CSV file and note attachments
    """
    action = '{action} {controller}'.format(
        action=gettext("Import"),
        controller=TRANSLATIONS['note']['title'])
    error = []

    upload_folder = os.path.join(INSTALL_DIRECTORY, 'upload')
    tmp_folder = os.path.join(upload_folder, 'aot_notes_tmp')

    try:
        if not form.notes_import_file.data:
            error.append('No file present')
        elif form.notes_import_file.data.filename == '':
            error.append('No file name')

        if not error:
            # Save file to upload directory
            filename = secure_filename(
                form.notes_import_file.data.filename)
            full_path = os.path.join(tmp_folder, filename)
            assure_path_exists(upload_folder)
            assure_path_exists(tmp_folder)
            form.notes_import_file.data.save(
                os.path.join(tmp_folder, filename))

            # Unzip file
            try:
                zip_ref = zipfile.ZipFile(full_path, 'r')
                zip_ref.extractall(tmp_folder)
                zip_ref.close()
            except Exception as err:
                logger.exception(1)
                error.append("Exception while extracting zip file: "
                             "{err}".format(err=err))

        if not error:
            found_csv = False
            for each_file in os.listdir(tmp_folder):
                if each_file.endswith('_notes_exported.csv') and not found_csv:
                    found_csv = True
                    count_notes = 0
                    count_notes_skipped = 0
                    count_attach = 0
                    logger.error(each_file)

                    file_csv = os.path.join(tmp_folder, each_file)
                    path_attachments = os.path.join(tmp_folder, 'attachments')

                    with open(file_csv, 'r' ) as theFile:
                        reader = csv.DictReader(theFile)
                        for line in reader:
                            if not Notes.query.filter(Notes.unique_id == line['UUID']).count():
                                count_notes += 1

                                new_note = Notes()
                                new_note.unique_id = line['UUID']
                                new_note.date_time = csv_time_to_utc(line['Time'])
                                new_note.name = line['Name']
                                new_note.note = line['Note']

                                tag_ids = []
                                tags = {}
                                for each_tag in line['Tags'].split(';'):
                                    tags[each_tag.split(',')[0]] = each_tag.split(',')[1]
                                    tag_ids.append(each_tag.split(',')[0])

                                for each_tag_id, each_tag_name in tags.items():
                                    if (not NoteTags.query.filter(NoteTags.unique_id == each_tag_id).count() and
                                            not NoteTags.query.filter(NoteTags.name == each_tag_name).count()):
                                        new_tag = NoteTags()
                                        new_tag.unique_id = each_tag_id
                                        new_tag.name = each_tag_name
                                        new_tag.save()

                                    elif (not NoteTags.query.filter(NoteTags.unique_id == each_tag_id).count() and
                                            NoteTags.query.filter(NoteTags.name == each_tag_name).count()):
                                        new_tag = NoteTags()
                                        new_tag.unique_id = each_tag_id
                                        new_tag.name = each_tag_name + str(uuid.uuid4())[:8]
                                        new_tag.save()

                                new_note.tags = ','.join(tag_ids)
                                new_note.files = line['Files']
                                new_note.save()

                                for each_file_name in line['Files'].split(','):
                                    count_attach += 1
                                    os.rename(os.path.join(path_attachments, each_file_name),
                                              os.path.join(PATH_NOTE_ATTACHMENTS, each_file_name))
                            else:
                                count_notes_skipped += 1

                    if (count_notes + count_attach) == 0:
                        error.append("0 imported, {notes} skipped".format(
                            notes=count_notes_skipped))
                    else:
                        flash(gettext("Imported %(notes)s notes and %(attach)s "
                                      "attachments", notes=count_notes,
                                      attach=count_attach),
                              "success")

            if not found_csv:
                error.append("Cannot import notes: Could not find CSV file in ZIP archive.")

    except Exception as err:
        error.append("Exception: {}".format(err))
    finally:
        if os.path.isdir(tmp_folder):
            shutil.rmtree(tmp_folder)  # Delete tmp directory

    flash_success_errors(error, action, url_for('routes_page.page_export'))


def _wall_tz(target_id=None):
    """노트·공지의 벽시계 칸이 뜻하는 시간대.

    - **장소에 붙은 노트**(target_id) → 그 장소의 현지 시계. '3-1 구역 관수
      확인 09:00' 은 그 구역의 09:00 이다 — 현지 시간 원칙(§7·§15.5). 장소의
      위치를 모르면 해석 체인이 시스템 시간대로 추정한다.
    - 장소 없는 노트·공지 → **쓰는 사람의 시계**(User.timezone, 없으면 시스템).

    저장(datetime_time_to_utc)과 편집 칸 채우기(utc_to_wall)가 **같은 함수**를
    써야 왕복이 맞는다 — 편집 화면이 UTC 원값을 채우고 저장이 이것으로 해석하던
    동안, 저장을 누를 때마다 시각이 시간대 오프셋만큼 밀렸다. 칸 옆에는
    어느 시계인지 적는다(`note_tz_label` / `viewer_tz_label`)."""
    if target_id:
        return _place_tz(target_id)
    from aot.utils.timekit import VIEWER, tz_of
    return tz_of(VIEWER)


def _place_tz(target_id):
    """장소의 시계 — 요청 안에서는 장소마다 한 번만 푼다(목록은 노트 수만큼 부른다)."""
    from aot.utils.timekit import tz_of
    return tz_of(target_id)


def utc_to_wall(dt, target_id=None):
    """저장된 UTC(naive=UTC) → 편집 칸에 채울 naive 벽시계.
    datetime_time_to_utc 의 역함수."""
    if dt is None:
        return None
    from aot.utils.timekit import VIEWER, to_tz
    return to_tz(dt, target_id if target_id else VIEWER).replace(tzinfo=None)


def utc_to_wall_str(dt, fmt='%Y-%m-%d %H:%M:%S', target_id=None):
    """utc_to_wall 을 칸에 넣을 문자열로. 없으면 ''."""
    wall = utc_to_wall(dt, target_id)
    return wall.strftime(fmt) if wall else ''


def note_time_text(note):
    """목록에 보일 노트 시각 — 그 노트의 시계(장소면 현지) + 오프셋 라벨."""
    if note is None or not note.date_time:
        return ''
    from aot.utils.timekit import to_tz, utc_offset_label
    tz = _wall_tz(getattr(note, 'target_id', None))
    return '{} ({})'.format(to_tz(note.date_time, tz).strftime('%Y-%m-%d %H:%M:%S'),
                            utc_offset_label(note.date_time, tz))


def note_wall_str(note):
    """노트 편집 칸을 채울 라벨 없는 벽시계 — 저장이 읽는 시계와 같다."""
    if note is None:
        return ''
    return utc_to_wall_str(note.date_time, target_id=getattr(note, 'target_id', None))


def note_tz_label(note):
    """노트 시각 칸 옆에 적을 '어느 시계인지' — 'Asia/Seoul (UTC+09:00)'."""
    from aot.utils.timekit import tz_label
    return tz_label(_wall_tz(getattr(note, 'target_id', None) if note is not None else None))


def csv_time_to_utc(text):
    """노트 CSV 'Time' → naive UTC. 오프셋이 있으면(현행 내보내기) 그 순간,
    없으면 옛 내보내기 형식이라 **시스템 시계**로 읽는다(그때의 내보내기는
    시스템 시계로 적었다). 가져오는 사람의 시계로 읽으면 옛 파일이 밀린다."""
    from datetime import timezone
    from aot.utils.timekit import FARM, tz_of, wall_to_utc
    text = str(text).strip()
    try:
        dt = datetime.strptime(text, '%Y-%m-%d %H:%M:%S%z')
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        naive = datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
        return wall_to_utc(naive, tz_of(FARM)).replace(tzinfo=None)


def datetime_time_to_utc(datetime_time, target_id=None):
    """Convert a user-entered naive datetime (in the writer's clock, `_wall_tz`)
    to naive UTC for storage.

    The previous implementation used time.mktime(), which interprets the naive
    value as the container OS timezone. Since the container is always UTC while
    users enter time in Misc.timezone, that drifted the stored value by the tz
    offset on every save. We now localize with the configured timezone.
    """
    from datetime import timezone
    if not datetime_time:
        return naive_utc(utc_now())
    try:
        if datetime_time.tzinfo is None:
            # Interpret the naive input as configured local time (DST-aware via pytz)
            local_dt = wall_to_utc(datetime_time, _wall_tz(target_id))
        else:
            local_dt = datetime_time
        return local_dt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return naive_utc(utc_now())


def get_note_tag_from_unique_id(tag_unique_id):
    if not tag_unique_id:
        return ""
    
    clean_id = tag_unique_id.strip()
    
    # 1. Try finding by Unique ID
    tag = NoteTags.query.filter(NoteTags.unique_id == clean_id).first()
    if tag and tag.name:
        return tag.name

    # 2. Try finding by Name (If stored as name directly)
    tag_by_name = NoteTags.query.filter(NoteTags.name == clean_id).first()
    if tag_by_name:
        return tag_by_name.name
        
    # 3. Fallback: Return the raw string (It might be a legacy text tag)
    return clean_id
