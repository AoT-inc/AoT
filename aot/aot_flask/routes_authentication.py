# coding=utf-8
# Trigger Reload
"""flask views that deal with user authentication."""

import datetime
import hmac
import logging
import os
import secrets
import socket
import time

import flask_login
from flask import (flash, jsonify, make_response, redirect, render_template,
                   request, session, url_for)
from flask.blueprints import Blueprint
from flask_babel import gettext
from sqlalchemy import func

from aot.config import (INSTALL_DIRECTORY, LANGUAGES, LOGIN_ATTEMPTS,
                           LOGIN_BAN_SECONDS, LOGIN_LOG_FILE, SQL_DATABASE_AOT)
from aot.config_translations import TRANSLATIONS
from aot.databases.models import AlembicVersion, Misc, RemoteAccessToken, Role, User
from aot.aot_flask.extensions import csrf, db
from aot.aot_flask.forms import forms_authentication
from aot.aot_flask.utils import utils_general
from aot.utils import audit, google_oauth
from aot.utils.audit import audit_log
from aot.utils.timekit import utc_now
from aot.utils.totp import verify_totp
from aot.aot_flask.utils import credential_rules
from aot.utils.utils import test_password, test_username

_GOOGLE_LOGIN_STATE_KEY = 'google_login_oauth_state'
# Password verified, second factor still pending. Holding the user id (not a
# logged-in session) means an attacker who only has the password cannot reach
# any authenticated route by stopping here.
_TOTP_PENDING_USER_KEY = 'totp_pending_user_id'
_TOTP_PENDING_REMEMBER_KEY = 'totp_pending_remember'

logger = logging.getLogger(__name__)

blueprint = Blueprint(
    'routes_authentication',
    __name__,
    static_folder='../static',
    template_folder='../templates'
)


def _display_host():
    """Name shown in the page header: the override, else the machine hostname.

    Inside a container the hostname is a random ID that means nothing to the
    person reading the page, so it is left out (empty string) unless the
    administrator set an override.
    """
    try:
        host = Misc.query.first().hostname_override
    except Exception:
        host = None
    if host:
        return host
    if os.path.exists('/.dockerenv'):
        return ''
    return socket.gethostname()


@blueprint.route('/create_admin', methods=('GET', 'POST'))
def create_admin():
    if admin_exists():
        flash(gettext(
            "Cannot access admin creation form if an admin user "
            "already exists."), "error")
        return redirect(url_for('routes_general.home'))

    # If login token cookie from previous session exists, delete
    if request.cookies.get('remember_token'):
        response = clear_cookie_auth()
        return response

    form_create_admin = forms_authentication.CreateAdmin()
    form_notice = forms_authentication.InstallNotice()
    form_language = forms_authentication.LanguageSelect()

    language = None

    host = _display_host()

    # Find user-selected language in AoT/.language
    try:
        lang_path = os.path.join(INSTALL_DIRECTORY, ".language")
        if os.path.exists(lang_path):
            with open(lang_path) as f:
                language_read = f.read().split(":")[0]
                if language_read and language_read in LANGUAGES:
                    language = language_read
    except Exception:
        pass

    if session.get('language'):
        language = session['language']

    if request.method == 'POST':
        if form_notice.acknowledge.data:
            mod_misc = Misc.query.first()
            mod_misc.dismiss_notification = 1
            db.session.commit()
        elif form_language.language.data:
            session['language'] = form_language.language.data
            language = form_language.language.data
        elif form_create_admin.validate():
            username = form_create_admin.username.data.lower()
            error = False
            if form_create_admin.password.data != form_create_admin.password_repeat.data:
                flash(gettext("Passwords do not match. Please try again."),
                      "error")
                error = True
            if not test_username(username):
                flash(credential_rules.invalid_username(), "error")
                error = True
            if not test_password(form_create_admin.password.data):
                flash(credential_rules.invalid_password(), "error")
                error = True
            if error:
                return render_template('create_admin.html',
                                       dict_translation=TRANSLATIONS,
                                       dismiss_notification=1,
                                       form_create_admin=form_create_admin,
                                       form_language=form_language,
                                       form_notice=form_notice,
                                       host=host,
                                       credential_rules_hint=credential_rules.rules_hint(),
                                       language=language,
                                       languages=LANGUAGES)

            new_user = User()
            new_user.name = username
            new_user.email = form_create_admin.email.data
            new_user.set_password(form_create_admin.password.data)
            new_user.role_id = 1  # Admin
            new_user.theme = '/static/css/bootstrap-4-themes/aot.css'

            # Find user-selected language in AoT/.language
            lang_path = os.path.join(INSTALL_DIRECTORY, ".language")
            try:
                if os.path.exists(lang_path):
                    with open(lang_path) as f:
                        language = f.read().split(":")[0]
                        if language and language in LANGUAGES:
                            new_user.language = language
            finally:
                if os.path.exists(lang_path):
                    try:
                        os.remove(lang_path)
                    except Exception:
                        pass

            try:
                new_user.save()
                flash(gettext("User '%(user)s' successfully created. Please "
                              "log in below.", user=username),
                      "success")
                return redirect(url_for('routes_authentication.login_check'))
            except Exception as except_msg:
                flash(gettext("Failed to create user '%(user)s': %(err)s",
                              user=username,
                              err=except_msg), "error")
        else:
            utils_general.flash_form_errors(form_create_admin)

    dismiss_notification = Misc.query.first().dismiss_notification

    return render_template('create_admin.html',
                           dict_translation=TRANSLATIONS,
                           dismiss_notification=dismiss_notification,
                           form_create_admin=form_create_admin,
                           form_language=form_language,
                           form_notice=form_notice,
                           host=host,
                           credential_rules_hint=credential_rules.rules_hint(),
                           language=language,
                           languages=LANGUAGES)


@blueprint.route('/login', methods=('GET', 'POST'))
def login_check():
    """Authenticate users of the web-UI."""
    if not admin_exists():
        return redirect('/create_admin')
    elif flask_login.current_user.is_authenticated:
        flash(gettext("Cannot access login page if you're already logged in"),
              "error")
        return redirect(url_for('routes_general.home'))

    settings = Misc.query.first()
    if settings.default_login_page == "password":
        return redirect(url_for('routes_authentication.login_password'))
    elif settings.default_login_page == "keypad":
        return redirect(url_for('routes_authentication.login_keypad'))
    return redirect(url_for('routes_authentication.login_password'))


@blueprint.route('/login_password', methods=('GET', 'POST'))
def login_password():
    """Authenticate users of the web-UI."""
    if not admin_exists():
        return redirect('/create_admin')
    elif flask_login.current_user.is_authenticated:
        flash(gettext("Cannot access login page if you're already logged in"),
              "error")
        return redirect(url_for('routes_general.home'))

    # Reaching the password page abandons any half-finished second-factor
    # attempt (e.g. the user hit Cancel on /login_totp).
    session.pop(_TOTP_PENDING_USER_KEY, None)
    session.pop(_TOTP_PENDING_REMEMBER_KEY, None)

    form_login = forms_authentication.Login()
    form_language = forms_authentication.LanguageSelect()

    language = None

    host = _display_host()

    # Find user-selected language in AoT/.language
    try:
        lang_path = os.path.join(INSTALL_DIRECTORY, ".language")
        if os.path.exists(lang_path):
            with open(lang_path) as f:
                language_read = f.read().split(":")[0]
                if language_read and language_read in LANGUAGES:
                    language = language_read
    except Exception:
        pass

    if session.get('language'):
        language = session['language']

    if request.method == 'POST':
        if form_language.language.data:
            session['language'] = form_language.language.data
        else:
            username = form_login.aot_username.data.lower()
            user_ip = utils_general.get_ip_address()

            # Lockout is now checked per-account, so it has to happen after we
            # know which account is being attempted (the old session-based
            # check ran before the POST was even read).
            locked_seconds = account_locked_seconds(username)
            if locked_seconds:
                flash(gettext(
                    "Too many failed login attempts. Please wait %(min)s "
                    "minutes before attempting to log in again",
                    min=int(locked_seconds / 60) + 1), "info")
                return redirect('/login')

            user = User.query.filter(
                func.lower(User.name) == username).first()

            if not user:
                login_log(username, 'NA', user_ip, 'NOUSER')
                failed_login(username, user_ip)
            elif not user.password_hash:
                # Google-signup accounts have no password set yet.
                login_log(username, 'NA', user_ip, 'FAIL')
                failed_login(username, user_ip)
            elif form_login.validate_on_submit():
                matched_hash = User().check_password(
                    form_login.aot_password.data, user.password_hash)

                # Encode stored password hash if it's a str
                password_hash = user.password_hash
                if isinstance(user.password_hash, str):
                    password_hash = user.password_hash.encode('utf-8')

                if hmac.compare_digest(matched_hash, password_hash):
                    user = User.query.filter(User.name == username).first()
                    if not user.is_approved:
                        flash(gettext(
                            "Your account is awaiting administrator "
                            "approval."), "info")
                        return redirect('/login')

                    if not user.is_enabled:
                        flash(gettext(
                            "This account has been disabled. Contact an "
                            "administrator."), "info")
                        return redirect('/login')

                    if user.totp_enabled:
                        # Password verified but the second factor is still
                        # outstanding — stash the pending user and hand off.
                        # Nothing is logged in yet.
                        session[_TOTP_PENDING_USER_KEY] = user.id
                        session[_TOTP_PENDING_REMEMBER_KEY] = bool(
                            form_login.remember.data)
                        return redirect(url_for(
                            'routes_authentication.login_totp'))

                    clear_failed_logins(user)
                    role_name = Role.query.filter(Role.id == user.role_id).first().name
                    login_log(username, role_name, user_ip, 'LOGIN')
                    audit_log(audit.LOGIN_SUCCESS, user_id=user.id,
                              username=user.name, ip_address=user_ip)

                    remember_me = True if form_login.remember.data else False
                    # 세션 고정 방지 — 반드시 login_user() **앞**에서 ID 를 갈아야
                    # 로그인 정보가 새 ID 에 실린다. (utils_general 주석 참조)
                    utils_general.regenerate_session_id()
                    flask_login.login_user(user, remember=remember_me)

                    return redirect(utils_general.after_login_url())
                else:
                    user = User.query.filter(User.name == username).first()
                    role_name = Role.query.filter(Role.id == user.role_id).first().name
                    login_log(username, role_name, user_ip, 'FAIL')
                    failed_login(username, user_ip)
            else:
                login_log(username, 'NA', user_ip, 'FAIL')
                failed_login(username, user_ip)

        return redirect('/login')

    return render_template('login_password.html',
                           dict_translation=TRANSLATIONS,
                           form_language=form_language,
                           form_login=form_login,
                           host=host,
                           language=language,
                           languages=LANGUAGES)


@blueprint.route('/login_totp', methods=('GET', 'POST'))
def login_totp():
    """Second factor prompt — reached only after the password was verified.

    The session holds just the pending user id; flask_login.login_user() is not
    called until a valid code arrives, so nothing authenticated is reachable in
    between. A wrong code counts toward the same account lockout as a wrong
    password, otherwise the second factor would be freely brute-forceable.
    """
    pending_user_id = session.get(_TOTP_PENDING_USER_KEY)
    if not pending_user_id:
        return redirect('/login')

    user = User.query.filter(User.id == pending_user_id).first()
    if not user or not user.totp_enabled:
        session.pop(_TOTP_PENDING_USER_KEY, None)
        session.pop(_TOTP_PENDING_REMEMBER_KEY, None)
        return redirect('/login')

    user_ip = utils_general.get_ip_address()

    locked_seconds = account_locked_seconds(user.name)
    if locked_seconds:
        session.pop(_TOTP_PENDING_USER_KEY, None)
        session.pop(_TOTP_PENDING_REMEMBER_KEY, None)
        flash(gettext(
            "Too many failed login attempts. Please wait %(min)s "
            "minutes before attempting to log in again",
            min=int(locked_seconds / 60) + 1), "info")
        return redirect('/login')

    if request.method == 'POST':
        code = request.form.get('totp_code', '')
        if verify_totp(user.totp_secret, code):
            remember_me = bool(session.get(_TOTP_PENDING_REMEMBER_KEY))
            session.pop(_TOTP_PENDING_USER_KEY, None)
            session.pop(_TOTP_PENDING_REMEMBER_KEY, None)

            clear_failed_logins(user)
            role = Role.query.filter(Role.id == user.role_id).first()
            login_log(user.name, role.name if role else 'NA', user_ip, 'LOGIN')
            audit_log(audit.LOGIN_SUCCESS, user_id=user.id, username=user.name,
                      ip_address=user_ip, detail='two-factor')

            # 세션 고정 방지 — 반드시 login_user() **앞**에서 ID 를 갈아야
            # 로그인 정보가 새 ID 에 실린다. (utils_general 주석 참조)
            utils_general.regenerate_session_id()
            flask_login.login_user(user, remember=remember_me)
            return redirect(utils_general.after_login_url())

        login_log(user.name, 'NA', user_ip, 'FAIL')
        failed_login(user.name, user_ip)
        # failed_login() may have just locked the account; the redirect below
        # re-enters this view, which re-checks the lock above.
        return redirect(url_for('routes_authentication.login_totp'))

    return render_template('login_totp.html', dict_translation=TRANSLATIONS)


@blueprint.route('/login_keypad', methods=('GET', 'POST'))
def login_keypad():
    """Authenticate users of the web-UI (with keypad)"""
    if not admin_exists():
        return redirect('/create_admin')

    elif flask_login.current_user.is_authenticated:
        flash(gettext("Cannot access login page if you're already logged in"),
              "error")
        return redirect(url_for('routes_general.home'))

    host = _display_host()

    # Lockout is per-account now, and the keypad login page doesn't yet know
    # which account is being attempted — the check happens in
    # login_keypad_code() once the code identifies a user.
    return render_template('login_keypad.html',
                           dict_translation=TRANSLATIONS,
                           host=host)


@blueprint.route('/login_keypad_code/', methods=('GET', 'POST'))
def login_keypad_code_empty():
    """Forward to keypad when no code entered."""
    time.sleep(2)
    flash(gettext("Please enter a code"), "error")
    return redirect('/login_keypad')


@blueprint.route('/login_keypad_code/<code>', methods=('GET', 'POST'))
def login_keypad_code(code):
    """Check code from keypad."""
    if not admin_exists():
        return redirect('/create_admin')

    elif flask_login.current_user.is_authenticated:
        flash(gettext("Cannot access login page if you're already logged in"),
              "error")
        return redirect(url_for('routes_general.home'))

    host = _display_host()

    user = User.query.filter(User.code == code).first()
    user_ip = utils_general.get_ip_address()

    if not user:
        # The keypad code itself identifies the account, so an unknown code has
        # no account to lock — per-IP rate limiting is the defence here.
        login_log(code, 'NA', user_ip, 'FAIL')
        audit_log(audit.LOGIN_FAILURE, result='failure', ip_address=user_ip,
                  detail='unknown keypad code')
        flash(gettext("Invalid Code"), "error")
        time.sleep(2)
    elif account_locked_seconds(user.name):
        flash(gettext(
            "Too many failed login attempts. Please wait %(min)s "
            "minutes before attempting to log in again",
            min=int(account_locked_seconds(user.name) / 60) + 1), "info")
        time.sleep(2)
    elif not user.is_approved:
        flash(gettext(
            "Your account is awaiting administrator approval."), "info")
        time.sleep(2)
    elif not user.is_enabled:
        flash(gettext(
            "This account has been disabled. Contact an administrator."),
            "info")
        time.sleep(2)
    else:
        clear_failed_logins(user)
        role_name = Role.query.filter(Role.id == user.role_id).first().name
        login_log(user.name, role_name, user_ip, 'LOGIN')
        audit_log(audit.LOGIN_SUCCESS, user_id=user.id, username=user.name,
                  ip_address=user_ip, detail='keypad')

        remember_me = True
        # 세션 고정 방지 — 반드시 login_user() **앞**에서 ID 를 갈아야
        # 로그인 정보가 새 ID 에 실린다. (utils_general 주석 참조)
        utils_general.regenerate_session_id()
        flask_login.login_user(user, remember=remember_me)

        return redirect(utils_general.after_login_url())

    return render_template('login_keypad.html',
                           dict_translation=TRANSLATIONS,
                           host=host)


@blueprint.route('/login/google/start', methods=['GET'])
def login_google_start():
    """Kick off 'Sign in with Google' from the login page (no session yet)."""
    if not admin_exists():
        return redirect('/create_admin')
    if flask_login.current_user.is_authenticated:
        return redirect(url_for('routes_general.home'))
    if not google_oauth.is_configured():
        flash(gettext("Google sign-in is not configured yet."), "warning")
        return redirect(url_for('routes_authentication.login_check'))

    # CSRF: random state stored in the session, verified on callback.
    state = secrets.token_urlsafe(24)
    session[_GOOGLE_LOGIN_STATE_KEY] = state
    consent_url = google_oauth.build_consent_url(state)
    if not consent_url:
        flash(gettext("Could not build the Google authorization URL."), "error")
        return redirect(url_for('routes_authentication.login_check'))
    return redirect(consent_url)


def complete_google_login(tokens, email):
    """Finish 'Sign in with Google' — called by
    routes_integrations.oauth_google_callback (the single physical OAuth
    callback URL registered in Google Cloud Console) once it has validated
    the login-intent state and exchanged the code for tokens. Matches the
    Google account's email to an existing User (logs in) or, if none
    matches, self-registers a new, unapproved User for an admin to review in
    Settings > Users.

    A separate '/login/google/callback' route is NOT used here: Google OAuth
    only accepts one registered redirect_uri per client
    (google_oauth.redirect_uri() is a single fixed value), so both the
    'connect my account' flow (already logged in) and this 'sign in with
    Google' flow (not logged in yet) must land on the same callback path —
    only the state-key that round-trips tells them apart."""
    if not admin_exists():
        return redirect('/create_admin')
    if flask_login.current_user.is_authenticated:
        return redirect(url_for('routes_general.home'))

    if not email:
        flash(gettext("Could not read your Google account's email address."),
              "error")
        return redirect(url_for('routes_authentication.login_check'))

    user_ip = utils_general.get_ip_address()
    user = User.query.filter(func.lower(User.email) == email.lower()).first()

    if user is not None:
        if not user.is_approved:
            flash(gettext(
                "Your account is awaiting administrator approval."), "info")
            return redirect(url_for('routes_authentication.login_check'))

        if not user.is_enabled:
            flash(gettext(
                "This account has been disabled. Contact an administrator."),
                "info")
            return redirect(url_for('routes_authentication.login_check'))

        role = Role.query.filter(Role.id == user.role_id).first()
        login_log(user.name, role.name if role else 'NA', user_ip, 'LOGIN (Google)')

        # 세션 고정 방지 — 반드시 login_user() **앞**에서 ID 를 갈아야
        # 로그인 정보가 새 ID 에 실린다. (utils_general 주석 참조)
        utils_general.regenerate_session_id()
        flask_login.login_user(user, remember=True)

        _link_google_calendar_connection(user.id, tokens, email)
        return redirect(utils_general.after_login_url())

    # No matching account by email — self-register, pending admin approval.
    guest_role = Role.query.filter_by(name='Guest').first()
    base_name = (email.split('@')[0] or 'google_user').lower()
    candidate = base_name
    suffix = 1
    while User.query.filter(func.lower(User.name) == candidate).first() is not None:
        suffix += 1
        candidate = "{}{}".format(base_name, suffix)

    new_user = User()
    new_user.name = candidate
    new_user.email = email
    new_user.role_id = guest_role.id if guest_role else None
    new_user.auth_provider = 'google'
    new_user.is_approved = False

    try:
        new_user.save()
    except Exception as except_msg:
        flash(gettext(
            "Failed to create your account: %(err)s", err=except_msg), "error")
        return redirect(url_for('routes_authentication.login_check'))

    login_log(candidate, 'NA', user_ip, 'SIGNUP (Google, pending approval)')
    flash(gettext(
        "Your Google account (%(email)s) was registered as '%(user)s' and is "
        "awaiting administrator approval before you can log in.",
        email=email, user=candidate), "info")
    return redirect(url_for('routes_authentication.login_check'))


def _link_google_calendar_connection(user_id, tokens, email):
    """Best-effort: if Google returned a refresh token during login, also
    establish/refresh this user's UserCalendarConnection (the same row used
    by Settings > Integrations) so signing in with Google also connects
    calendar sync, instead of requiring a second, separate connect step."""
    if not tokens.get('refresh_token'):
        return
    try:
        from datetime import timezone
        from aot.databases.models import UserCalendarConnection

        connection = (UserCalendarConnection.query
                      .filter_by(user_id=user_id, provider='google')
                      .first())
        if connection is None:
            connection = UserCalendarConnection(user_id=user_id, provider='google')
            db.session.add(connection)

        connection.set_refresh_token(tokens['refresh_token'])
        connection.set_access_token(tokens.get('access_token'))
        connection.token_expiry = datetime.datetime.fromtimestamp(
            tokens['expires_at'], tz=timezone.utc).replace(tzinfo=None)
        connection.scope = tokens.get('scope')
        connection.account_email = email
        connection.is_active = True
        if not connection.google_calendar_id:
            connection.google_calendar_id = 'primary'
        db.session.commit()
    except Exception:
        logger.exception("Failed to link Google calendar connection for user %s", user_id)


@blueprint.route("/logout")
@flask_login.login_required
def logout():
    """Log out of the web-ui."""
    user = User.query.filter(User.name == flask_login.current_user.name).first()
    role_name = Role.query.filter(Role.id == user.role_id).first().name
    login_log(user.name,
              role_name,
              request.environ.get('REMOTE_ADDR', 'unknown address'),
              'LOGOUT')
    audit_log(audit.LOGOUT, user_id=user.id, username=user.name)
    # flask-login logout
    flask_login.logout_user()

    response = clear_cookie_auth()

    flash(gettext("Successfully logged out"), 'success')
    return response


@blueprint.route('/newremote/', methods=('POST',))
@csrf.exempt  # server-to-server enrollment call (urllib3/requests), no browser CSRF token
def newremote():
    """One-time enrollment: a hub AoT proves knowledge of a real admin
    password and receives a dedicated, revocable remote-access token in
    return. The token is NOT the account's password hash — losing it
    only exposes remote-admin access to this one hub, and it can be
    revoked/rotated (RemoteAccessToken.revoked) without touching the
    user's real login credentials.

    POST-only (was GET with credentials in the query string — those end
    up in access logs, proxy logs, and referrers).
    """
    username = request.form.get('user')
    pass_word = request.form.get('passw')
    totp_code = request.form.get('totp', '')
    user_ip = utils_general.get_ip_address()

    def _refuse(message):
        return jsonify(status=1, error_msg=message, token=None,
                       certificate=None)

    # 일반 로그인(/login_password + /login_totp)과 같은 검사를 거친다 — 계정
    # 잠금·실패 기록·승인·사용 여부·2단계 인증. 예전에는 비밀번호만 맞으면
    # 토큰을 냈고 그 토큰이 /remote_login 에서 곧바로 세션이 되어, TOTP 를 켠
    # 계정도 비밀번호 하나로 로그인됐다(2026-12-19 권한 감사 H-3).
    locked_seconds = account_locked_seconds(username)
    if locked_seconds:
        return _refuse(gettext(
            "Too many failed login attempts. Please wait %(min)s "
            "minutes before attempting to log in again",
            min=int(locked_seconds / 60) + 1))

    user = User.query.filter(User.name == username).first()
    password_ok = False
    if user and pass_word and user.password_hash:
        candidate = User().check_password(pass_word, user.password_hash)
        stored = user.password_hash
        if isinstance(stored, str):
            stored = stored.encode('utf-8')
        password_ok = hmac.compare_digest(candidate, stored)

    if not password_ok:
        failed_login(username, user_ip)
        return _refuse("Unable to authenticate with user and password.")

    if not user.is_approved or not user.is_enabled:
        return _refuse("Unable to authenticate with user and password.")

    if user.totp_enabled:
        if not totp_code:
            # 틀린 시도로 세지 않는다 — 코드 칸을 비운 첫 시도는 "2단계가 필요하다" 를
            # 알려 주는 것뿐이고, 비밀번호는 이미 맞았다.
            return _refuse(gettext(
                "This account uses two-factor authentication. Enter the "
                "current code from the authenticator app."))
        if not verify_totp(user.totp_secret, totp_code):
            failed_login(user.name, user_ip)
            return _refuse(gettext("Invalid two-factor code."))

    clear_failed_logins(user)
    try:
        with open('/opt/AoT/aot/aot_flask/ssl_certs/cert.pem', 'r') as cert:
            certificate_data = cert.read()
    except Exception:
        certificate_data = None

    raw_token = RemoteAccessToken.generate_raw_token()
    token_row = RemoteAccessToken()
    token_row.user_id = user.id
    token_row.token_hash = RemoteAccessToken.hash_token(raw_token)
    token_row.label = request.remote_addr or ''
    token_row.created_at = utc_now()
    db.session.add(token_row)
    db.session.commit()

    audit_log(audit.REMOTE_TOKEN_ISSUE, user_id=user.id,
              username=user.name, target_type='RemoteAccessToken',
              target_id=token_row.unique_id,
              detail='remote admin enrollment'
                     + (' (two-factor)' if user.totp_enabled else ''))

    return jsonify(status=0,
                   error_msg=None,
                   token=raw_token,
                   certificate=certificate_data)


@blueprint.route('/remote_login', methods=('POST',))
@csrf.exempt  # server-to-server call using the token issued by newremote()
def remote_admin_login():
    """Authenticate a Remote Admin session using a previously issued
    RemoteAccessToken (never the account's password hash — see newremote())."""
    token = request.form.get('token', None)
    username = request.form.get('username', None)

    if username and token:
        user = User.query.filter(func.lower(User.name) == username).first()
    else:
        user = None

    token_row = RemoteAccessToken.find_valid(user.id, token) if user else None

    # 일반 로그인과 같이 승인 대기·사용 중지 계정은 들이지 않는다. 계정 잠금은
    # 여기서 보지 않는다 — 잠금은 비밀번호·2단계 실패로 걸리는데, 그것으로 이미
    # 발급된 허브 토큰까지 막으면 남이 틀린 비밀번호를 넣는 것만으로 원격 관리를
    # 끊을 수 있다. 토큰 자체가 별도의 자격이다(폐기는 RemoteAccessToken.revoked).
    if token_row and not (user.is_approved and user.is_enabled):
        token_row = None

    if token_row:
        token_row.last_used_at = utc_now()
        db.session.commit()

        # 세션 고정 방지 — 반드시 login_user() **앞**에서 ID 를 갈아야
        # 로그인 정보가 새 ID 에 실린다. (utils_general 주석 참조)
        utils_general.regenerate_session_id()
        flask_login.login_user(user, remember=False)
        return "Logged in via Remote Admin"
    else:
        return "ERROR"


@blueprint.route('/auth/')
@flask_login.login_required
def remote_auth():
    """Checks authentication for remote admin."""
    return "authenticated"


def admin_exists():
    """Verify that at least one admin user exists."""
    return User.query.filter_by(role_id=1).count()


def check_database_version_issue():
    if len(AlembicVersion.query.all()) > 1:
        flash(gettext(
            "A check of your database indicates there is an issue with your"
            " database version number. To resolve this issue, move"
            " your aot.db from %(path)s to a "
            "different location (or delete it) and a new database will be "
            "generated in its place.", path=SQL_DATABASE_AOT), "error")


def account_locked_seconds(username):
    """Return remaining lockout seconds for username, or 0 if not locked.

    Server-side and per-account. The old implementation kept the counter in the
    Flask session, so an attacker only had to drop the cookie to reset it —
    which made LOGIN_ATTEMPTS decorative. Rate limiting (app.py, per-IP) stays
    as the second layer.
    """
    if not username:
        return 0
    try:
        user = User.query.filter(func.lower(User.name) == username.lower()).first()
        if not user or not user.locked_until:
            return 0
        locked_until = user.locked_until
        if locked_until.tzinfo is None:
            locked_until = locked_until.replace(tzinfo=datetime.timezone.utc)
        remaining = (locked_until - utc_now()).total_seconds()
        if remaining <= 0:
            # Lockout expired — clear it so the next failure starts a fresh count.
            user.locked_until = None
            user.failed_login_count = 0
            db.session.commit()
            return 0
        return int(remaining)
    except Exception:
        logger.exception("Failed to check account lockout for %s", username)
        return 0


def failed_login(username=None, user_ip=None):
    """Record a failed attempt server-side and lock the account past the limit.

    Locking is per-account, which is a known denial-of-service trade-off (a
    third party can lock someone out by guessing wrong). LOGIN_BAN_SECONDS is
    short (10 min by default) to bound that, and the lockout is recorded in the
    audit log so an admin can see it happening.
    """
    if not username:
        flash(gettext('Failed Login'), "error")
        return

    try:
        user = User.query.filter(func.lower(User.name) == username.lower()).first()
        if not user:
            # Unknown username: nothing to lock (and we must not create a row —
            # that would leak which names exist). Per-IP rate limiting covers it.
            audit_log(audit.LOGIN_FAILURE, result='failure', username=username,
                      ip_address=user_ip, detail='unknown username')
            flash(gettext('Failed Login'), "error")
            return

        user.failed_login_count = (user.failed_login_count or 0) + 1

        if user.failed_login_count >= LOGIN_ATTEMPTS:
            user.locked_until = utc_now() + datetime.timedelta(
                seconds=LOGIN_BAN_SECONDS)
            user.failed_login_count = 0
            db.session.commit()
            audit_log(audit.LOGIN_LOCKED, result='failure', username=username,
                      ip_address=user_ip, user_id=user.id,
                      detail='locked for {}s after {} failed attempts'.format(
                          LOGIN_BAN_SECONDS, LOGIN_ATTEMPTS))
            flash(gettext(
                "Too many failed login attempts. Please wait %(min)s "
                "minutes before attempting to log in again",
                min=int(LOGIN_BAN_SECONDS / 60) + 1), "error")
        else:
            db.session.commit()
            audit_log(audit.LOGIN_FAILURE, result='failure', username=username,
                      ip_address=user_ip, user_id=user.id)
            flash(gettext('Failed Login (%(count)s/%(max)s)',
                          count=user.failed_login_count,
                          max=LOGIN_ATTEMPTS), "error")
    except Exception:
        db.session.rollback()
        logger.exception("Failed to record failed login for %s", username)
        flash(gettext('Failed Login'), "error")


def clear_failed_logins(user):
    """Reset the failure counter after a successful authentication."""
    try:
        if user.failed_login_count or user.locked_until:
            user.failed_login_count = 0
            user.locked_until = None
            db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Failed to clear login failures for %s", user.name)


def login_log(user, group, ip, status):
    """Write to login log (timestamp in user-local timezone)."""
    from aot.utils.timekit import utc_now
    from aot.utils.timekit import to_tz, FARM
    with open(LOGIN_LOG_FILE, 'a+') as log_file:
        log_file.write(
            '{dt:%Y-%m-%d %H:%M:%S%z}: {stat} {user} ({grp}), {ip}\n'.format(
                dt=to_tz(utc_now(), FARM), stat=status,
                user=user, grp=group, ip=ip))


def clear_cookie_auth():
    """Delete authentication cookies."""
    response = make_response(redirect('/login'))
    session.clear()
    response.set_cookie('remember_token', '', expires=0)
    return response
