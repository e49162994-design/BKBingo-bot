from gevent import monkey

monkey.patch_all()

from datetime import datetime
import hashlib
import hmac
import json
import os
import random
import re
import threading
import time
import urllib.parse

from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from flask_mail import Mail, Message
from flask_socketio import SocketIO, emit
from flask_sqlalchemy import SQLAlchemy
import requests
import sqlalchemy as sa
from sqlalchemy import func
import urllib3
from werkzeug.security import check_password_hash, generate_password_hash

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'bkbingo_secret_key_2026')

# SMTP (Flask-Mail) Configuration
app.config['MAIL_SERVER'] = os.environ.get('MAIL_SERVER', 'smtp.gmail.com')
app.config['MAIL_PORT'] = int(os.environ.get('MAIL_PORT', 587))
app.config['MAIL_USE_TLS'] = os.environ.get('MAIL_USE_TLS', 'true').lower() == 'true'
app.config['MAIL_USERNAME'] = os.environ.get('EMAIL_USER', 'your_email@gmail.com')
app.config['MAIL_PASSWORD'] = os.environ.get('EMAIL_PASS', 'your_app_password')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('EMAIL_USER', 'your_email@gmail.com')

mail = Mail(app)

database_url = os.environ.get('DATABASE_URL', 'sqlite:///bkbingo.db')
if database_url.startswith('postgres://'):
  database_url = database_url.replace('postgres://', 'postgresql://', 1)

app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 300,
}

db = SQLAlchemy(app)
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='gevent')

TELEGRAM_BOT_TOKEN = os.environ.get(
    'TELEGRAM_BOT_TOKEN', '8852306556:AAGCcWI48c-ghqVObl_fsyWN3aendz6sgeg'
)
TELEGRAM_ADMIN_CHAT_ID = os.environ.get('TELEGRAM_ADMIN_CHAT_ID', '')
ADMIN_SECRET_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')

CARD_PRICE = 10.00
MIN_WITHDRAWAL_AMOUNT = 100.00

PROCESSED_TIDS = set()

state_lock = threading.RLock()
taken_cards_global = []
game_timer = 60
game_active = False
sold_cards_in_round = []
drawn_balls = []
available_numbers = list(range(1, 76))
DRAW_INTERVAL = 5

OTP_STORAGE = {}

round_winners = []
invalid_claimed_cards = set()
winner_lock = threading.Lock()
winner_finalize_scheduled = False
round_finished_event = threading.Event()


def verify_telegram_init_data(init_data: str, bot_token: str) -> dict | None:
  """Telegram WebApp initData HMAC-SHA256 ፊርማ ያረጋግጣል። ትክክል ከሆነ የተጠቃሚውን dict ይመልሳል።"""
  if not init_data or not bot_token:
    return None
  try:
    parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop('hash', None)
    if not received_hash:
      return None

    auth_date = int(parsed.get('auth_date', '0'))
    if auth_date and (time.time() - auth_date) > 86400:
      return None

    data_check_string = '\n'.join(
        f'{k}={v}' for k, v in sorted(parsed.items())
    )
    secret_key = hmac.new(
        b'WebAppData', bot_token.encode('utf-8'), hashlib.sha256
    ).digest()
    computed_hash = hmac.new(
        secret_key, data_check_string.encode('utf-8'), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
      return None

    user_raw = parsed.get('user')
    if user_raw:
      user_obj = json.loads(user_raw)
      if isinstance(user_obj, dict) and user_obj.get('id'):
        return user_obj
    return None
  except Exception as e:
    print('Telegram initData verification error:', e)
    return None


def verify_user_password(stored_password: str | None, plain_password: str) -> tuple[bool, bool]:
  """(is_valid, needs_rehash) ይመልሳል።"""
  if not stored_password or not plain_password:
    return False, False
  if stored_password.startswith(('pbkdf2:', 'scrypt:', 'argon2:')):
    return check_password_hash(stored_password, plain_password), False
  if hmac.compare_digest(stored_password, plain_password):
    return True, True
  return False, False


def is_admin_authenticated() -> bool:
  return bool(session.get('is_admin') or session.get('admin_logged'))


def background_game_loop():
  global game_timer, game_active, taken_cards_global, sold_cards_in_round, drawn_balls, available_numbers, round_winners, invalid_claimed_cards, winner_finalize_scheduled
  while True:
    try:
      round_finished_event.clear()

      with winner_lock:
        round_winners = []
        invalid_claimed_cards = set()
        winner_finalize_scheduled = False

      with state_lock:
        game_active = False
        game_timer = 60
        taken_cards_global = []
        sold_cards_in_round = []
        drawn_balls = []
        available_numbers = list(range(1, 76))

      socketio.emit('reset_game', {})
      socketio.emit('update_selected_cards', {'taken_cards': []})

      while True:
        if round_finished_event.is_set():
          break
        with state_lock:
          current_t = game_timer
          current_sold = len(sold_cards_in_round)
        if current_t <= 0:
          break
        socketio.emit(
            'timer_update',
            {'time_left': current_t, 'sold_count': current_sold},
        )
        socketio.sleep(1)
        with state_lock:
          game_timer -= 1

      if round_finished_event.is_set():
        continue

      with state_lock:
        sold_count = len(sold_cards_in_round)
        if sold_count == 0:
          continue
        game_active = True
        total_pool = sold_count * CARD_PRICE
        derash = total_pool * 0.90

      socketio.emit('game_started', {'derash': derash})

      round_rng = random.Random()
      round_balls = list(range(1, 76))
      round_rng.shuffle(round_balls)
      with state_lock:
        available_numbers = list(round_balls)

      for ball in round_balls:
        with state_lock:
          if not game_active:
            break
        if round_finished_event.is_set():
          break

        with state_lock:
          drawn_balls.append(ball)

        socketio.emit('number_drawn', {'number': ball})

        steps = int(DRAW_INTERVAL * 10)
        for _ in range(steps):
          with state_lock:
            if not game_active:
              break
          if round_finished_event.is_set():
            break
          socketio.sleep(0.1)

      if not round_finished_event.is_set():
        socketio.sleep(5)
    except Exception as e:
      print('Background Game Loop Error:', e)
      socketio.sleep(1)


def start_background_loop():
  socketio.start_background_task(background_game_loop)


start_background_loop()


class User(db.Model):
  __tablename__ = 'users'
  id = db.Column(db.Integer, primary_key=True)
  user_id = db.Column(db.String(100), unique=True, nullable=False)
  phone = db.Column(db.String(50), nullable=True)
  username = db.Column(db.String(100), nullable=True)
  full_name = db.Column(db.String(150), nullable=True)
  email = db.Column(db.String(120), nullable=True)
  password = db.Column(db.String(255), nullable=True)
  balance = db.Column(db.Float, default=0.00)
  is_active = db.Column(db.Boolean, default=True)
  is_suspended = db.Column(db.Boolean, default=False)
  kyc_verified = db.Column(db.Boolean, default=False)


class AdminUser(db.Model):
  __tablename__ = 'admin_users'
  id = db.Column(db.Integer, primary_key=True)
  username = db.Column(db.String(100), unique=True, nullable=False)
  contact = db.Column(db.String(100), nullable=False)
  password = db.Column(db.String(200), nullable=False)


class Deposit(db.Model):
  __tablename__ = 'deposits'
  id = db.Column(db.Integer, primary_key=True)
  user_id = db.Column(db.String(100), nullable=False)
  amount = db.Column(db.Float, nullable=False)
  transaction_ref = db.Column(db.String(100), nullable=True)
  sms_text = db.Column(db.Text, nullable=True)
  method = db.Column(db.String(50), nullable=True)
  status = db.Column(db.String(20), default='Pending')
  created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Transaction(db.Model):
  __tablename__ = 'transactions'
  id = db.Column(db.Integer, primary_key=True)
  user_id = db.Column(db.String(100), nullable=False)
  type = db.Column(db.String(50), nullable=False)
  amount = db.Column(db.Float, nullable=False)
  account = db.Column(db.String(100), nullable=True)
  method = db.Column(db.String(50), nullable=True)
  status = db.Column(db.String(20), default='pending')
  created_at = db.Column(db.DateTime, default=datetime.utcnow)


class PasswordResetRequest(db.Model):
  __tablename__ = 'password_reset_requests'
  id = db.Column(db.Integer, primary_key=True)
  user_identifier = db.Column(db.String(100), nullable=False)
  status = db.Column(db.String(20), default='Pending')
  created_at = db.Column(db.DateTime, default=datetime.utcnow)


class SupportTicket(db.Model):
  __tablename__ = 'support_tickets'
  id = db.Column(db.Integer, primary_key=True)
  user_id = db.Column(db.String(100), nullable=True)
  full_name = db.Column(db.String(150), nullable=True)
  username = db.Column(db.String(100), nullable=True)
  subject = db.Column(db.String(200), nullable=True)
  message = db.Column(db.Text, nullable=False)
  attachment = db.Column(db.String(255), nullable=True)
  status = db.Column(db.String(20), default='Pending')
  admin_reply = db.Column(db.Text, nullable=True)
  created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VerifiedSMSReceipt(db.Model):
  __tablename__ = 'verified_sms_receipts'
  id = db.Column(db.Integer, primary_key=True)
  transaction_ref = db.Column(db.String(100), unique=True, nullable=False)
  amount = db.Column(db.Float, nullable=False)
  sender_phone = db.Column(db.String(50), nullable=True)
  sms_text = db.Column(db.Text, nullable=False)
  received_at = db.Column(db.DateTime, default=datetime.utcnow)


with app.app_context():
  db.create_all()
  try:
    db.session.execute(
        sa.text('ALTER TABLE users ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE;')
    )
    db.session.execute(
        sa.text('ALTER TABLE users ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE;')
    )
    db.session.execute(
        sa.text('ALTER TABLE users ADD COLUMN IF NOT EXISTS kyc_verified BOOLEAN DEFAULT FALSE;')
    )
    db.session.execute(
        sa.text('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS account VARCHAR(100);')
    )
    db.session.execute(
        sa.text('ALTER TABLE transactions ADD COLUMN IF NOT EXISTS method VARCHAR(50);')
    )
    db.session.execute(
        sa.text('ALTER TABLE deposits ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP;')
    )
    db.session.execute(
        sa.text('ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS full_name VARCHAR(150);')
    )
    db.session.execute(
        sa.text('ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS username VARCHAR(100);')
    )
    db.session.execute(
        sa.text('ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS subject VARCHAR(200);')
    )
    db.session.execute(
        sa.text('ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS admin_reply TEXT;')
    )
    db.session.commit()
  except Exception as e:
    db.session.rollback()
    print('Column migration notice:', e)


def send_telegram_notification(message, reply_markup=None):
  if not TELEGRAM_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
    return
  try:
    url = f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage'
    payload = {
        'chat_id': TELEGRAM_ADMIN_CHAT_ID,
        'text': message,
        'parse_mode': 'Markdown',
    }
    if reply_markup:
      payload['reply_markup'] = reply_markup
    requests.post(url, json=payload, timeout=5)
  except Exception as e:
    print('Telegram Notification Error:', e)


@socketio.on('connect')
def handle_connect():
  with state_lock:
    taken_copy = list(taken_cards_global)
    timer_copy = game_timer
    sold_copy = list(sold_cards_in_round)
    active_copy = game_active
    balls_copy = list(drawn_balls)

  emit('update_selected_cards', {'taken_cards': taken_copy})
  emit(
      'timer_update',
      {'time_left': timer_copy, 'sold_count': len(sold_copy)},
  )

  if active_copy:
    total_pool = len(sold_copy) * CARD_PRICE
    derash = total_pool * 0.90

    emit('game_started', {'derash': derash})
    for ball in balls_copy:
      emit('number_drawn', {'number': ball})
    emit('sync_sold_cards', {'sold_cards': sold_copy})


@socketio.on('get_user_active_cards')
def handle_get_user_active_cards(data):
  user_id = str(data.get('user_id') or '').strip()
  if not user_id:
    return

  with state_lock:
    active_copy = game_active
    balls_copy = list(drawn_balls)
    sold_copy = list(sold_cards_in_round)

  if not active_copy and len(balls_copy) == 0 and len(sold_copy) == 0:
    emit(
        'restore_user_cards',
        {'game_active': False, 'cards': [], 'drawn_balls': []},
        room=request.sid,
    )
    return

  user_cards = []
  for item in sold_copy:
    if str(item.get('user_id')) == user_id:
      cid = item.get('card_id')
      matrix = generate_bingo_matrix(cid)
      user_cards.append({'card_id': cid, 'matrix': matrix})

  has_cards = len(user_cards) > 0

  emit(
      'restore_user_cards',
      {
          'game_active': active_copy if has_cards else False,
          'cards': user_cards,
          'drawn_balls': balls_copy if has_cards else [],
      },
      room=request.sid,
  )


@socketio.on('login_user')
def handle_login_user(data):
  identifier = str(data.get('identifier') or '').strip()
  password = str(data.get('password') or '').strip()

  if not identifier or not password:
    emit(
        'auth_response',
        {'success': False, 'msg': 'እባክዎ መግቢያ መረጃዎን ሙሉ በሙሉ ይሙሉ!'},
        room=request.sid,
    )
    return

  try:
    user = User.query.filter(
        sa.or_(
            User.email == identifier,
            User.phone == identifier,
            User.username == identifier,
            User.user_id == identifier,
        )
    ).first()

    if not user:
      emit(
          'auth_response',
          {'success': False, 'msg': 'የተሳሳተ ኢሜይል/ስልክ/ዩዘርኔም ወይም የይለፍ ቃል!'},
          room=request.sid,
      )
      return

    is_valid, needs_rehash = verify_user_password(user.password, password)
    if not is_valid:
      emit(
          'auth_response',
          {'success': False, 'msg': 'የተሳሳተ ኢሜይል/ስልክ/ዩዘርኔም ወይም የይለፍ ቃል!'},
          room=request.sid,
      )
      return

    if needs_rehash:
      user.password = generate_password_hash(password)
      db.session.commit()

    if user.is_suspended:
      emit(
          'auth_response',
          {'success': False, 'msg': 'አካውንትዎ ታግዷል!'},
          room=request.sid,
      )
      return

    session['user_id'] = user.user_id
    session['logged_in'] = True

    emit(
        'auth_response',
        {
            'success': True,
            'msg': 'እንኳን ደህና መጡ!',
            'user_id': user.user_id,
            'balance': float(user.balance or 0.0),
            'full_name': user.full_name,
        },
        room=request.sid,
    )
  except Exception as e:
    db.session.rollback()
    print('Login Error:', e)
    emit(
        'auth_response',
        {'success': False, 'msg': 'የመግቢያ ስህተት አጋጥሟል፤ እንደገና ይሞክሩ!'},
        room=request.sid,
    )


@socketio.on('register_user')
def handle_register_user(data):
  full_name = str(data.get('full_name') or '').strip()
  username = str(data.get('username') or '').strip()
  email = str(data.get('email') or '').strip()
  phone = str(data.get('phone') or '').strip()
  password = str(data.get('password') or '').strip()
  user_id = str(phone or email or username or f'user_{int(time.time())}')

  if not full_name or not password or (not email and not phone):
    emit(
        'auth_response',
        {'success': False, 'msg': 'እባክዎ ትክክለኛ መረጃ እና የይለፍ ቃል ይሙሉ!'},
        room=request.sid,
    )
    return

  if len(password) < 6:
    emit(
        'auth_response',
        {'success': False, 'msg': 'የይለፍ ቃሉ ቢያንስ 6 ፊደላት/ቁጥሮች መሆን አለበት!'},
        room=request.sid,
    )
    return

  try:
    filters = [User.user_id == user_id]
    if email:
      filters.append(User.email == email)
    if phone:
      filters.append(User.phone == phone)
    if username:
      filters.append(User.username == username)

    existing = User.query.filter(sa.or_(*filters)).first()
    if existing:
      emit(
          'auth_response',
          {
              'success': False,
              'msg': 'ይህ ኢሜይል፣ ስልክ ቁጥር ወይም ዩዘርኔም አስቀድሞ ተመዝግቧል!',
          },
          room=request.sid,
      )
      return

    user = User(
        user_id=user_id,
        full_name=full_name,
        username=username or None,
        email=email or None,
        phone=phone or None,
        password=generate_password_hash(password),
        balance=0.00,
        is_active=True,
        is_suspended=False,
        kyc_verified=False,
    )
    db.session.add(user)
    db.session.commit()

    session['user_id'] = user.user_id
    session['logged_in'] = True

    emit(
        'auth_response',
        {
            'success': True,
            'msg': (
                'ምዝገባው በተሳካ ሁኔታ ተጠናቋል። ለመጫወት እባክዎ ቢያንስ 10 ብር ዲፖዚት'
                ' ያድርጉ!'
            ),
            'user_id': user.user_id,
            'balance': float(user.balance or 0.0),
            'full_name': user.full_name,
        },
        room=request.sid,
    )

  except Exception as e:
    db.session.rollback()
    emit(
        'auth_response',
        {'success': False, 'msg': f'ስህተት ተፈጥሯል: {str(e)}'},
        room=request.sid,
    )


@socketio.on('telegram_auto_login')
@socketio.on('telegram_login')
def handle_telegram_auto_login(data):
  init_data = str(data.get('init_data') or '')
  verified_tg_user = verify_telegram_init_data(init_data, TELEGRAM_BOT_TOKEN)

  if not verified_tg_user:
    emit(
        'auth_response',
        {'success': False, 'msg': 'የቴሌግራም ማረጋገጫ አልተሳካም፤ እባክዎ በቦቱ በኩል ይክፈቱ!'},
        room=request.sid,
    )
    return

  tg_id = str(verified_tg_user.get('id') or '').strip()
  if not tg_id:
    emit(
        'auth_response',
        {'success': False, 'msg': 'የቴሌግራም መረጃ ማግኘት አልተቻለም!'},
        room=request.sid,
    )
    return

  first_name = str(verified_tg_user.get('first_name') or '').strip()
  last_name = str(verified_tg_user.get('last_name') or '').strip()
  username = str(verified_tg_user.get('username') or f'tg_user_{tg_id}').strip()
  full_name = f'{first_name} {last_name}'.strip() or username

  try:
    user = User.query.filter_by(user_id=tg_id).first()

    if not user:
      existing_by_uname = User.query.filter_by(username=username).first()
      if existing_by_uname and str(existing_by_uname.phone or '').startswith('TG_'):
        old_uid = existing_by_uname.user_id
        existing_by_uname.user_id = tg_id
        existing_by_uname.full_name = full_name
        if old_uid and old_uid != tg_id:
          Deposit.query.filter_by(user_id=old_uid).update({'user_id': tg_id})
          Transaction.query.filter_by(user_id=old_uid).update({'user_id': tg_id})
          SupportTicket.query.filter_by(user_id=old_uid).update({'user_id': tg_id})
        user = existing_by_uname
      else:
        user = User(
            user_id=tg_id,
            full_name=full_name,
            username=username,
            phone=f'TG_{tg_id}',
            password=generate_password_hash(f'tg_pass_{tg_id}_{os.urandom(8).hex()}'),
            balance=0.00,
            is_active=True,
            is_suspended=False,
            kyc_verified=False,
        )
        db.session.add(user)
    else:
      if full_name:
        user.full_name = full_name
      if verified_tg_user.get('username'):
        user.username = username

    db.session.commit()

    if user.is_suspended:
      emit(
          'auth_response',
          {'success': False, 'msg': 'አካውንትዎ ታግዷል!'},
          room=request.sid,
      )
      return

    session['user_id'] = user.user_id
    session['logged_in'] = True

    emit(
        'auth_response',
        {
            'success': True,
            'msg': f'እንኳን ደህና መጡ {user.full_name or username}!',
            'user_id': user.user_id,
            'balance': float(user.balance or 0.0),
            'full_name': user.full_name,
        },
        room=request.sid,
    )

  except Exception as e:
    db.session.rollback()
    print('Telegram Auto Login Error:', e)
    emit(
        'auth_response',
        {'success': False, 'msg': 'በራስ-ሰር መመዝገብ አልተቻለም፤ እንደገና ይሞክሩ!'},
        room=request.sid,
    )


@socketio.on('link_telegram_account')
def handle_link_telegram_account(data):
  init_data = str(data.get('init_data') or '')
  verified_tg_user = verify_telegram_init_data(init_data, TELEGRAM_BOT_TOKEN)
  tg_id = str((verified_tg_user or data.get('telegram_user') or {}).get('id') or data.get('telegram_id') or '').strip()
  identifier = str(data.get('identifier') or '').strip()

  if not tg_id or not identifier:
    emit(
        'auth_response',
        {
            'success': False,
            'msg': '⚠️ እባክዎ ስልክ ቁጥር ወይም ኢሜይል በትክክል ይሙሉ!',
        },
        room=request.sid,
    )
    return

  existing_user = User.query.filter(
      sa.or_(
          User.email == identifier,
          User.phone == identifier,
          User.user_id == identifier,
          User.username == identifier,
      )
  ).first()

  if not existing_user:
    emit(
        'auth_response',
        {
            'success': False,
            'msg': (
                '⚠️ ይህ ስልክ ቁጥር ወይም ኢሜይል በሲስተሙ ውስጥ አልተገኘም! እባክዎ "አዲስ'
                ' አካውንት በራስ-ሰር ፍጠር" የሚለውን ይጠቀሙ።'
            ),
        },
        room=request.sid,
    )
    return

  already_linked = User.query.filter(
      User.user_id == tg_id, User.id != existing_user.id
  ).first()
  if already_linked and not str(already_linked.phone or '').startswith('TG_'):
    emit(
        'auth_response',
        {
            'success': False,
            'msg': '⚠️ ይህ የቴሌግራም አካውንት ከሌላ መለያ ጋር አስቀድሞ ተያይዟል!',
        },
        room=request.sid,
    )
    return

  try:
    tg_temp_user = User.query.filter_by(user_id=tg_id).first()

    if tg_temp_user and tg_temp_user.id != existing_user.id:
      if tg_temp_user.balance and tg_temp_user.balance > 0:
        existing_user.balance = float(existing_user.balance or 0.0) + float(
            tg_temp_user.balance
        )

      Deposit.query.filter_by(user_id=tg_temp_user.user_id).update(
          {'user_id': existing_user.user_id}
      )
      Transaction.query.filter_by(user_id=tg_temp_user.user_id).update(
          {'user_id': existing_user.user_id}
      )
      SupportTicket.query.filter_by(user_id=tg_temp_user.user_id).update(
          {'user_id': existing_user.user_id}
      )

      db.session.delete(tg_temp_user)
      db.session.flush()

    old_existing_uid = existing_user.user_id
    existing_user.user_id = tg_id
    if old_existing_uid and old_existing_uid != tg_id:
      Deposit.query.filter_by(user_id=old_existing_uid).update({'user_id': tg_id})
      Transaction.query.filter_by(user_id=old_existing_uid).update({'user_id': tg_id})
      SupportTicket.query.filter_by(user_id=old_existing_uid).update({'user_id': tg_id})

    db.session.commit()

    session['user_id'] = existing_user.user_id
    session['logged_in'] = True

    emit(
        'auth_response',
        {
            'success': True,
            'msg': (
                f'አካውንትዎ በተሳካ ሁኔታ ተያይዟል! ቀሪ ሂሳብዎ:'
                f' {existing_user.balance} ETB'
            ),
            'user_id': existing_user.user_id,
            'balance': float(existing_user.balance or 0.0),
            'full_name': existing_user.full_name,
        },
        room=request.sid,
    )

  except Exception as e:
    db.session.rollback()
    print('Telegram Account Linking Error:', str(e))
    emit(
        'auth_response',
        {
            'success': False,
            'msg': 'አካውንቱን ማያያዝ አልተቻለም፤ እባክዎ እንደገና ይሞክሩ!',
        },
        room=request.sid,
    )


@socketio.on('telegram_auto_register')
def handle_telegram_auto_register(data):
  init_data = str(data.get('init_data') or '')
  tg_user = verify_telegram_init_data(init_data, TELEGRAM_BOT_TOKEN) or data.get('telegram_user', {})
  tg_id = str(tg_user.get('id', '')).strip()
  identifier = str(data.get('identifier') or '').strip()
  first_name = str(tg_user.get('first_name') or '').strip()
  last_name = str(tg_user.get('last_name') or '').strip()
  username = str(tg_user.get('username') or f'tg_user_{tg_id}').strip()
  full_name = f'{first_name} {last_name}'.strip() or username

  if not tg_id:
    emit(
        'auth_response',
        {'success': False, 'msg': 'የቴሌግራም መረጃ ማግኘት አልተቻለም!'},
        room=request.sid,
    )
    return

  try:
    if identifier:
      conflict_user = User.query.filter(
          sa.or_(User.email == identifier, User.phone == identifier)
      ).first()
      if conflict_user and conflict_user.user_id != tg_id:
        emit(
            'auth_response',
            {
                'success': False,
                'msg': '⚠️ ይህ ስልክ ቁጥር ወይም ኢሜይል በሌላ ተጠቃሚ ተይዟል!',
            },
            room=request.sid,
        )
        return

    user = User.query.filter_by(user_id=tg_id).first()

    if not user:
      user = User(
          user_id=tg_id,
          full_name=full_name,
          username=username,
          phone=identifier if identifier and '@' not in identifier else f'TG_{tg_id}',
          email=identifier if '@' in identifier else None,
          password=generate_password_hash(f'tg_pass_{tg_id}_{os.urandom(8).hex()}'),
          balance=0.00,
          is_active=True,
          is_suspended=False,
          kyc_verified=False,
      )
      db.session.add(user)
    else:
      if identifier:
        if '@' in identifier:
          user.email = identifier
        else:
          user.phone = identifier
      if full_name:
        user.full_name = full_name

    db.session.commit()

    if user.is_suspended:
      emit(
          'auth_response',
          {'success': False, 'msg': 'አካውንትዎ ታግዷል!'},
          room=request.sid,
      )
      return

    session['user_id'] = user.user_id
    session['logged_in'] = True

    emit(
        'auth_response',
        {
            'success': True,
            'msg': f'እንኳን ደህና መጡ {full_name}! አዲስ አካውንትዎ ተፈጥሯል።',
            'user_id': user.user_id,
            'balance': float(user.balance or 0.0),
            'full_name': user.full_name,
        },
        room=request.sid,
    )
  except Exception as e:
    db.session.rollback()
    print('Telegram Auto Register Error:', e)
    emit(
        'auth_response',
        {'success': False, 'msg': 'አዲስ አካውንት መፍጠር አልተቻለም!'},
        room=request.sid,
    )


@socketio.on('send_otp_request')
def handle_send_otp_request(data):
  identity = str(data.get('identity') or '').strip()
  if not identity:
    emit(
        'otp_sent_response',
        {
            'success': False,
            'msg': 'እባክዎ የተመዘገቡበትን ኢሜይል ወይም መለያ ያስገቡ!',
        },
        room=request.sid,
    )
    return

  user = User.query.filter(
      sa.or_(
          User.email == identity,
          User.phone == identity,
          User.username == identity,
          User.user_id == identity,
      )
  ).first()

  if not user or not user.email:
    emit(
        'otp_sent_response',
        {
            'success': False,
            'msg': 'ይህ አካውንት ወይም የተያያዘ ኢሜይል በሲስተሙ ውስጥ አልተገኘም!',
        },
        room=request.sid,
    )
    return

  otp_code = str(random.randint(100000, 999999))
  OTP_STORAGE[user.email] = {'otp': otp_code, 'expires': time.time() + 300}

  try:
    msg = Message(
        subject='BKBINGO PRO - የይለፍ ቃል ማግኛ ኮድ (OTP)',
        recipients=[user.email],
        body=(
            f'ሰላም {user.full_name or "ተጫዋች"}፣\n\nየይለፍ ቃልዎን ለመቀየር'
            f' የተጠየቀው የማረጋገጫ ኮድ (OTP): {otp_code} ነው።\nይህ ኮድ'
            ' የሚያገለግለው ለ 5 ደቂቃዎች ብቻ ነው።\n\nእናመሰግናለን!\nBKBINGO PRO'
            ' Team'
        ),
    )
    mail.send(msg)

    emit(
        'otp_sent_response',
        {
            'success': True,
            'msg': (
                f'የማረጋገጫ ኮድ (OTP) በኢሜይል አድራሻዎ ({user.email}) ተልኳል።'
            ),
        },
        room=request.sid,
    )

  except Exception as e:
    print('SMTP Email Send Error:', e)
    emit(
        'otp_sent_response',
        {
            'success': False,
            'msg': (
                'ኢሜይል መላክ አልተቻለም፤ እባክዎ የ SMTP ቅንብሮችዎን ይፈትሹ!'
            ),
        },
        room=request.sid,
    )


@socketio.on('verify_otp_and_reset')
def handle_verify_otp_and_reset(data):
  identity = str(data.get('identity') or '').strip()
  otp = str(data.get('otp') or '').strip()
  new_password = str(data.get('new_password') or '').strip()

  if not identity or not otp or not new_password:
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'እባክዎ መረጃውን ሙሉ በሙሉ ይሙሉ!'},
        room=request.sid,
    )
    return

  if len(new_password) < 6:
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'የይለፍ ቃሉ ቢያንስ 6 ፊደላት/ቁጥሮች መሆን አለበት!'},
        room=request.sid,
    )
    return

  user = User.query.filter(
      sa.or_(
          User.email == identity,
          User.phone == identity,
          User.username == identity,
          User.user_id == identity,
      )
  ).first()

  target_key = user.email if user and user.email else identity
  stored_data = OTP_STORAGE.get(target_key)

  if not stored_data:
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'እባክዎ መጀመሪያ የኮድ ጥያቄ ይላኩ!'},
        room=request.sid,
    )
    return

  if time.time() > stored_data['expires']:
    OTP_STORAGE.pop(target_key, None)
    emit(
        'password_reset_response',
        {
            'success': False,
            'msg': 'የ OTP ኮዱ ጊዜው አልፎበታል! እባክዎ እንደገና ይሞክሩ።',
        },
        room=request.sid,
    )
    return

  if not hmac.compare_digest(str(stored_data['otp']), otp):
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'ያስገቡት የ OTP ኮድ ስህተት ነው!'},
        room=request.sid,
    )
    return

  if not user:
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'ተጠቃሚው አልተገኘም!'},
        room=request.sid,
    )
    return

  try:
    user.password = generate_password_hash(new_password)
    db.session.commit()
    OTP_STORAGE.pop(target_key, None)

    emit(
        'password_reset_response',
        {
            'success': True,
            'msg': (
                'የይለፍ ቃልዎ በተሳካ ሁኔታ ተቀይሯል! አሁን በአዲሱ የይለፍ ቃልዎ መግባት'
                ' ይችላሉ።'
            ),
        },
        room=request.sid,
    )
  except Exception as e:
    db.session.rollback()
    print('Password reset error:', e)
    emit(
        'password_reset_response',
        {'success': False, 'msg': 'የይለፍ ቃል መቀየር አልተቻለም!'},
        room=request.sid,
    )


@app.route('/api/user-history', methods=['GET'])
def get_user_history():
  user_id = request.args.get('user_id')
  if not user_id:
    return jsonify({'success': False, 'history': []}), 400

  try:
    deposits = (
        Deposit.query.filter_by(user_id=str(user_id))
        .order_by(Deposit.id.desc())
        .all()
    )
    transactions = (
        Transaction.query.filter_by(user_id=str(user_id))
        .order_by(Transaction.id.desc())
        .all()
    )

    history_list = []

    for d in deposits:
      history_list.append({
          'type': f"ዲፖዚት ({d.method or 'Telebirr'})",
          'amount': f'+{d.amount} ETB',
          'status': d.status,
          'date': (
              d.created_at.strftime('%Y-%m-%d %H:%M') if d.created_at else 'N/A'
          ),
      })

    for t in transactions:
      sign = '+' if t.type == 'deposit' else '-'
      history_list.append({
          'type': f"{t.type.capitalize()} ({t.method or 'N/A'})",
          'amount': f'{sign}{t.amount} ETB',
          'status': t.status,
          'date': (
              t.created_at.strftime('%Y-%m-%d %H:%M') if t.created_at else 'N/A'
          ),
      })

    return jsonify({'success': True, 'history': history_list}), 200
  except Exception as e:
    print('User History Error:', e)
    return jsonify({'success': False, 'history': []}), 500


@app.route('/api/submit-support', methods=['POST'])
def api_submit_support():
  try:
    data = request.get_json() or request.form
    full_name = data.get('full_name') or data.get('name') or 'ያልታወቀ'
    username = data.get('username') or 'N/A'
    subject = data.get('subject') or data.get('issue_type') or 'የድጋፍ ጥያቄ'
    message = data.get('message') or ''
    user_id = data.get('user_id') or session.get('user_id') or 'guest'

    if not message:
      return (
          jsonify({'success': False, 'message': 'እባክዎ መልዕክትዎን ይጻፉ!'}),
          400,
      )

    ticket = SupportTicket(
        user_id=str(user_id),
        full_name=full_name,
        username=username,
        subject=subject,
        message=message,
        status='Pending',
    )
    db.session.add(ticket)
    db.session.commit()

    admin_msg = (
        f'🎧 *አዲስ የድጋፍ ጥያቄ (Support Ticket # {ticket.id})*\n\n'
        f'- **ስም:** {full_name}\n'
        f'- **ዩዘርኔም:** `{username}`\n'
        f'- **ርዕስ:** {subject}\n'
        f'- **መልዕክት:** {message}'
    )
    send_telegram_notification(admin_msg)

    return (
        jsonify(
            {'success': True, 'message': 'የድጋፍ ጥያቄዎ በተሳካ ሁኔታ ተልኳል!'}
        ),
        200,
    )
  except Exception as e:
    db.session.rollback()
    print('Support Submission Error:', e)
    return (
        jsonify({'success': False, 'message': 'የሲስተም ስህተት አጋጥሟል!'}),
        500,
    )


@socketio.on('submit_support_ticket')
def handle_submit_support_ticket(data):
  try:
    user_id = str(data.get('user_id') or session.get('user_id') or 'guest')
    full_name = data.get('full_name') or 'ያልታወቀ'
    username = data.get('username') or 'N/A'
    issue_type = data.get('issue_type') or 'የድጋፍ ጥያቄ'
    message = data.get('message')

    if not message:
      return

    ticket = SupportTicket(
        user_id=user_id,
        full_name=full_name,
        username=username,
        subject=issue_type,
        message=message,
        status='Pending',
    )
    db.session.add(ticket)
    db.session.commit()

    admin_msg = (
        f'🎧 *አዲስ የድጋፍ ጥያቄ (Support Ticket # {ticket.id})*\n\n'
        f'- **ስም:** {full_name}\n'
        f'- **ዩዘርኔም:** `{username}`\n'
        f'- **ርዕስ:** {issue_type}\n'
        f'- **መልዕክት:** {message}'
    )
    send_telegram_notification(admin_msg)
    emit(
        'support_response',
        {'success': True, 'msg': 'ጥያቄዎ ገብቷል!'},
        room=request.sid,
    )
  except Exception as e:
    db.session.rollback()
    print('Support Ticket Error:', e)


@app.route('/admin/support', methods=['GET'])
def admin_support():
  if not is_admin_authenticated():
    return redirect(url_for('admin_login'))

  try:
    tickets = SupportTicket.query.order_by(SupportTicket.id.desc()).all()
  except Exception as e:
    print('Support route error:', e)
    tickets = []

  return render_template('admin_support.html', tickets=tickets)


@app.route('/admin/support/<int:ticket_id>/reply', methods=['POST'])
def admin_support_reply(ticket_id):
  if not is_admin_authenticated():
    return jsonify({'success': False, 'message': 'Unauthorized'}), 403

  data = request.get_json() or {}
  reply_text = data.get('admin_reply')

  try:
    ticket = SupportTicket.query.get(ticket_id)
    if not ticket:
      return jsonify({'success': False, 'message': 'ጥያቄው አልተገኘም'})

    ticket.admin_reply = reply_text
    ticket.status = 'Answered'
    db.session.commit()

    socketio.emit(
        'support_reply_received',
        {'ticket_id': ticket.id, 'user_id': ticket.user_id, 'reply': reply_text},
    )

    return jsonify({'success': True, 'message': 'ምላሹ በተሳካ ሁኔታ ተልኳል!'})
  except Exception as e:
    db.session.rollback()
    print('Support reply error:', e)
    return jsonify(
        {'success': False, 'message': 'የዳታቤዝ ስህተት አጋጥሟል!'}
    )


@app.route('/api/my-support-tickets', methods=['GET'])
def get_user_support_tickets():
  user_id = request.args.get('user_id') or session.get('user_id')
  if not user_id:
    return jsonify({'tickets': []})

  tickets = (
      SupportTicket.query.filter_by(user_id=str(user_id))
      .order_by(SupportTicket.id.desc())
      .all()
  )
  result = [
      {
          'id': t.id,
          'subject': t.subject,
          'message': t.message,
          'status': t.status,
          'admin_reply': t.admin_reply,
          'created_at': (
              t.created_at.strftime('%Y-%m-%d %H:%M') if t.created_at else ''
          ),
      }
      for t in tickets
  ]

  return jsonify({'tickets': result})


@socketio.on('get_registered_users')
def handle_get_registered_users(data):
  if not is_admin_authenticated():
    return
  users_list = [
      {
          'user_id': u.user_id,
          'phone': u.phone,
          'username': u.username,
          'full_name': u.full_name,
          'email': u.email,
          'balance': float(u.balance or 0.0),
      }
      for u in User.query.all()
  ]
  emit('registered_users_list', {'users': users_list}, room=request.sid)


@socketio.on('get_admin_stats')
def handle_get_admin_stats(data):
  if not is_admin_authenticated():
    return
  total_users = User.query.count()
  with state_lock:
    total_revenue = len(sold_cards_in_round) * CARD_PRICE
  emit(
      'admin_stats_data',
      {'total_users': total_users, 'total_revenue': total_revenue},
      room=request.sid,
  )


@socketio.on('get_pending_deposits')
def handle_get_pending_deposits(data):
  if not is_admin_authenticated():
    return
  pending_list = Deposit.query.filter_by(status='Pending').all()
  deposits_data = [
      {
          'id': d.id,
          'user_id': d.user_id,
          'amount': d.amount,
          'transaction_ref': d.transaction_ref,
          'method': d.method,
          'status': d.status,
      }
      for d in pending_list
  ]
  emit('admin_deposits_data', {'deposits': deposits_data}, room=request.sid)


@socketio.on('admin_broadcast')
def handle_admin_broadcast(data):
  if not is_admin_authenticated():
    return
  message = data.get('message')
  if message:
    socketio.emit('receive_broadcast', {'text': message})


@socketio.on('send_chat_message')
def handle_send_chat_message(data):
  user_id = str(data.get('user_id', '')).strip()
  message = str(data.get('message', '')).strip()

  if not user_id or not message:
    return

  user = User.query.filter_by(user_id=user_id).first()
  sender_name = (
      (user.full_name or user.username or f'ተጫዋች {user_id[-4:]}')
      if user
      else f'ተጫዋች {user_id[-4:]}'
  )

  if len(message) > 150:
    message = message[:150]

  socketio.emit(
      'new_chat_message',
      {
          'user_id': user_id,
          'sender_name': sender_name,
          'message': message,
          'time': datetime.now().strftime('%H:%M'),
      },
  )


def extract_transaction_info(sms_text):
  try:
    tid_match = re.search(
        r'(?:Txn ID|TID)\s*[:=]?\s*([A-Za-z0-9]{8,15})', sms_text, re.IGNORECASE
    )
    if tid_match:
      return tid_match.group(1).upper()

    general_match = re.search(r'\b([A-Z0-9]{10,15})\b', sms_text)
    if general_match:
      return general_match.group(1).upper()

    return None
  except Exception:
    return None


def extract_amount_from_sms(sms_text):
  try:
    amount_match = re.search(
        r'([\d,]+\.\d{2})\s*(?:Br|ETB|ብር|Birr)?', sms_text, re.IGNORECASE
    )
    if amount_match:
      cleaned_amt = amount_match.group(1).replace(',', '')
      return float(cleaned_amt)
    return 0.0
  except Exception:
    return 0.0


def extract_sender_phone(sms_text):
  try:
    phone_match = re.search(r'(09\d{8}|2519\d{8}|2517\d{8})', sms_text)
    if phone_match:
      return phone_match.group(1)
    return None
  except Exception:
    return None


@app.route('/api/receive-sms', methods=['POST'])
def receive_sms():
  try:
    data = request.get_json() or {}
    message = str(data.get('message', ''))

    if (
        'BIRUK RETA' not in message
        and 'BIRUK RETA DARGE' not in message
        and 'you received' not in message.lower()
    ):
      return 'ignored - not merchant', 200

    tid = extract_transaction_info(message)
    amount = extract_amount_from_sms(message)
    sender_phone = extract_sender_phone(message)

    if tid and amount > 0:
      existing_sms = VerifiedSMSReceipt.query.filter_by(
          transaction_ref=tid
      ).first()
      if not existing_sms:
        verified_receipt = VerifiedSMSReceipt(
            transaction_ref=tid,
            amount=amount,
            sender_phone=sender_phone,
            sms_text=message,
        )
        db.session.add(verified_receipt)
        db.session.commit()

    return 'success', 200
  except Exception as e:
    db.session.rollback()
    print('Webhook Error:', str(e))
    return 'error', 500


@socketio.on('request_deposit')
def handle_request_deposit(data):
  try:
    user_id = str(data.get('user_id') or '').strip()
    user_entered_amount = float(data.get('amount', 0))
    sms_text = str(data.get('sms_text', '')).strip()
    tx_ref = (
        data.get('tx_ref') or data.get('transaction_ref') or ''
    ).strip().upper()
    method = str(data.get('method') or 'Telebirr/CBE Merchant').strip()

    if not user_id or user_entered_amount <= 0 or not sms_text:
      emit(
          'deposit_response',
          {
              'status': 'error',
              'message': (
                  '⚠️ እባክዎ ሙሉ መረጃ እና የኤስኤምኤስ ደረሰኝ በትክክል ይሙሉ!'
              ),
          },
          room=request.sid,
      )
      return

    extracted_tid = extract_transaction_info(sms_text) or tx_ref
    extracted_amount = extract_amount_from_sms(sms_text)

    if not extracted_tid:
      emit(
          'deposit_response',
          {
              'status': 'error',
              'message': (
                  '❌ የተሳሳተ ወይም ያልተረጋገጠ ደረሰኝ ነው! (TID አልተገኘም)'
              ),
          },
          room=request.sid,
      )
      return

    already_used = (
        extracted_tid in PROCESSED_TIDS
        or Deposit.query.filter(
            Deposit.transaction_ref == extracted_tid,
            Deposit.status.in_(['Approved', 'Completed']),
        ).first()
        is not None
    )
    if already_used:
      emit(
          'deposit_response',
          {
              'status': 'error',
              'message': (
                  '❌ ይህ የክፍያ ደረሰኝ (TID) ከዚህ በፊት ጥቅም ላይ ውሏል!'
                  ' (Duplicate Receipt)'
              ),
          },
          room=request.sid,
      )
      return

    verified_sms = VerifiedSMSReceipt.query.filter_by(
        transaction_ref=extracted_tid
    ).first()

    if verified_sms:
      if float(verified_sms.amount) != float(user_entered_amount):
        emit(
            'deposit_response',
            {
                'status': 'error',
                'message': (
                    f'❌ የገባው የብር መጠን ({user_entered_amount} ብር)'
                    ' ከትክክለኛው የደረሰኝ መጠን'
                    f' ({verified_sms.amount} ብር) ጋር አይዛመድም!'
                ),
            },
            room=request.sid,
        )
        return
      actual_amount = float(verified_sms.amount)
    else:
      if extracted_amount > 0 and float(extracted_amount) != float(
          user_entered_amount
      ):
        emit(
            'deposit_response',
            {
                'status': 'error',
                'message': '❌ የገባው የብር መጠን ከደረሰኙ መጠን ጋር አይዛመድም!',
            },
            room=request.sid,
        )
        return
      actual_amount = float(
          user_entered_amount if user_entered_amount > 0 else extracted_amount
      )

    if actual_amount <= 0:
      emit(
          'deposit_response',
          {'status': 'error', 'message': '❌ የተሳሳተ የገንዘብ መጠን!'},
          room=request.sid,
      )
      return

    user = User.query.filter_by(user_id=user_id).with_for_update().first()
    if not user:
      emit(
          'deposit_response',
          {'status': 'error', 'message': 'ተጠቃሚው አልተገኘም!'},
          room=request.sid,
      )
      return

    user.balance = round(float(user.balance or 0.0) + actual_amount, 2)

    deposit = Deposit(
        user_id=user_id,
        amount=actual_amount,
        transaction_ref=extracted_tid,
        sms_text=sms_text,
        method=method,
        status='Approved',
    )
    db.session.add(deposit)

    tx_record = Transaction(
        user_id=user_id,
        type='deposit',
        amount=actual_amount,
        method=method,
        status='completed',
    )
    db.session.add(tx_record)
    db.session.commit()
    PROCESSED_TIDS.add(extracted_tid)

    send_telegram_notification(
        f'✅ *አውቶማቲክ ዲፖዚት ጸደቀ*\n- ተጠቃሚ: `{user_id}`\n- መጠን:'
        f' *{actual_amount} ብር*\n- TID: `{extracted_tid}`'
    )

    emit(
        'balance_update',
        {'user_id': user_id, 'balance': float(user.balance)},
        room=request.sid,
    )
    emit(
        'deposit_response',
        {
            'status': 'success',
            'message': (
                f'🎉 የ {actual_amount} ብር ዲፖዚትዎ በትክክል ተረጋግጦ አካውንትዎ ላይ'
                ' ተጨምሯል!'
            ),
            'dep_id': deposit.id,
        },
        room=request.sid,
    )
  except Exception as e:
    db.session.rollback()
    print('Deposit Validation Error:', e)
    emit(
        'deposit_response',
        {
            'status': 'error',
            'message': '⚠️ የክፍያ ማረጋገጫ ሲስተም ስህተት አጋጥሟል!',
        },
        room=request.sid,
    )


@socketio.on('request_withdrawal')
def handle_request_withdrawal(data):
  try:
    user_id = str(data.get('user_id') or '').strip()
    amount = round(float(data.get('amount', 0)), 2)
    account = str(data.get('account') or '').strip()
    method = str(data.get('method') or 'Telebirr').strip()

    if not user_id or not account:
      emit(
          'withdrawal_response',
          {
              'success': False,
              'msg': '⚠️ እባክዎ የሂሳብ/ስልክ ቁጥር በትክክል ይሙሉ!',
          },
          room=request.sid,
      )
      return

    if amount < MIN_WITHDRAWAL_AMOUNT:
      emit(
          'withdrawal_response',
          {
              'success': False,
              'msg': (
                  f'⚠️ ዝቅተኛው የማውጣት መጠን {int(MIN_WITHDRAWAL_AMOUNT)} ብር እና'
                  ' ከዚያ በላይ መሆን አለበት!'
              ),
          },
          room=request.sid,
      )
      return

    user = User.query.filter_by(user_id=user_id).with_for_update().first()
    if not user:
      emit(
          'withdrawal_response',
          {'success': False, 'msg': '⚠️ ተጠቃሚው አልተገኘም!'},
          room=request.sid,
      )
      return

    current_bal = round(float(user.balance or 0.0), 2)
    if current_bal < amount:
      emit(
          'withdrawal_response',
          {
              'success': False,
              'msg': (
                  f'⚠️ በቂ ቀሪ ሂሳብ የለዎትም! (ያሎት: {current_bal:.2f} ETB)'
              ),
          },
          room=request.sid,
      )
      return

    # ባላንስ ወዲያውኑ ይያዛል/ይቀነሳል፤ አድሚኑ reject ካደረገ ይመለሳል
    user.balance = round(current_bal - amount, 2)

    tx_record = Transaction(
        user_id=user_id,
        type='withdrawal',
        amount=amount,
        account=account,
        method=method,
        status='pending',
    )
    db.session.add(tx_record)
    db.session.commit()

    emit(
        'balance_update',
        {'user_id': user_id, 'balance': float(user.balance)},
        room=request.sid,
    )

    admin_msg = (
        f'📤 *አዲስ የገንዘብ ማውጣት (Withdrawal) ጥያቄ*\n\n'
        f'- ጥያቄ ID: `{tx_record.id}`\n'
        f'- ተጠቃሚ ID: `{user_id}`\n'
        f"- ስም: {user.full_name or 'N/A'}\n"
        f'- መጠን: *{amount:.2f} ብር*\n'
        f'- ዘዴ: {method}\n'
        f'- አካውንት/ስልክ: `{account}`'
    )
    send_telegram_notification(admin_msg)

    emit(
        'withdrawal_response',
        {
            'success': True,
            'msg': (
                f'📤 የ {amount:.2f} ብር የዊዝድሮ ጥያቄዎ በተሳካ ሁኔታ ተልኳል! አድሚኑ'
                ' ሲያረጋግጠው አካውንትዎ ይለቀቃል።'
            ),
        },
        room=request.sid,
    )

  except Exception as e:
    db.session.rollback()
    print('Withdrawal Request Error:', e)
    emit(
        'withdrawal_response',
        {'success': False, 'msg': '⚠️ የሲስተም ስህተት አጋጥሟል!'},
        room=request.sid,
    )


@socketio.on('get_user_balance')
def handle_get_balance(data):
  user_id = str(data.get('user_id') or '').strip()
  if not user_id or user_id == 'None':
    return
  user = User.query.filter_by(user_id=user_id).first()
  if not user:
    return

  emit(
      'balance_update',
      {'user_id': user_id, 'balance': float(user.balance or 0.0)},
      room=request.sid,
  )


@socketio.on('select_card')
def handle_select_card(data):
  global game_active, taken_cards_global, sold_cards_in_round, game_timer

  user_id = str(data.get('user_id') or '').strip()
  if not user_id:
    emit('error_msg', {'msg': '⚠️ እባክዎ መጀመሪያ ይግቡ!'}, room=request.sid)
    return

  try:
    card_id = int(data.get('card_id'))
  except Exception:
    card_id = -1

  if card_id < 1 or card_id > 500:
    emit(
        'error_msg',
        {'msg': 'የተሳሳተ የካርቴላ ቁጥር! (ከ 1 እስከ 500 ይምረጡ)'},
        room=request.sid,
    )
    return

  with state_lock:
    if game_active:
      emit(
          'error_msg',
          {'msg': 'ጨዋታው ተጀምሯል! እባክዎ የሚቀጥለውን ዙር ይጠብቁ።'},
          room=request.sid,
      )
      return

    user_cards_count = sum(
        1 for item in sold_cards_in_round if str(item.get('user_id')) == user_id
    )
    if user_cards_count >= 2:
      emit(
          'error_msg',
          {'msg': '⚠️ በአንድ ዙር ቢበዛ 2 ካርቴላ ብቻ መግዛት ይቻላል!'},
          room=request.sid,
      )
      return

    if card_id in taken_cards_global:
      emit('error_msg', {'msg': 'ይህ ካርቴላ ተይዟል!'}, room=request.sid)
      return

    try:
      user = User.query.filter_by(user_id=user_id).with_for_update().first()
      if not user:
        emit('error_msg', {'msg': 'ተጠቃሚው አልተገኘም!'}, room=request.sid)
        return

      if user.is_suspended:
        emit('error_msg', {'msg': 'አካውንትዎ ታግዷል!'}, room=request.sid)
        return

      current_bal = round(float(user.balance or 0.0), 2)
      if current_bal < CARD_PRICE:
        emit(
            'error_msg',
            {
                'msg': (
                    '⚠️ ለመጫወት ቢያንስ 10 ብር እና ከዚያ በላይ ዲፖዚት ማድረግ'
                    ' አለብዎት!'
                )
            },
            room=request.sid,
        )
        return

      if game_active or card_id in taken_cards_global:
        db.session.rollback()
        emit('error_msg', {'msg': 'ይህ ካርቴላ ተይዟል ወይም ጨዋታው ጀምሯል!'}, room=request.sid)
        return

      user.balance = round(current_bal - CARD_PRICE, 2)
      db.session.commit()

      taken_cards_global.append(card_id)
      sold_cards_in_round.append({'user_id': user_id, 'card_id': card_id})
      taken_copy = list(taken_cards_global)
      timer_copy = game_timer
      sold_count_copy = len(sold_cards_in_round)
      new_balance = float(user.balance)
    except Exception as e:
      db.session.rollback()
      print('Select card DB error:', e)
      emit('error_msg', {'msg': 'ካርቴላ መግዛት አልተቻለም፤ እንደገና ይሞክሩ!'}, room=request.sid)
      return

  matrix = generate_bingo_matrix(card_id)

  emit(
      'balance_update',
      {'user_id': user_id, 'balance': new_balance},
      room=request.sid,
  )
  emit(
      'card_confirmed',
      {
          'card_id': card_id,
          'matrix': matrix,
          'new_balance': new_balance,
      },
      room=request.sid,
  )
  socketio.emit('update_selected_cards', {'taken_cards': taken_copy})
  socketio.emit(
      'timer_update',
      {'time_left': timer_copy, 'sold_count': sold_count_copy},
  )


@socketio.on('unselect_card')
def handle_unselect_card(data):
  global game_active, taken_cards_global, sold_cards_in_round, game_timer
  user_id = str(data.get('user_id') or '').strip()
  try:
    card_id = int(data.get('card_id', 0))
  except Exception:
    card_id = 0

  if not user_id or card_id < 1 or card_id > 500:
    return

  with state_lock:
    if game_active:
      emit(
          'card_unselected',
          {
              'success': False,
              'msg': 'ጨዋታው ስለጀመረ ካርቴላ መቀየር አይቻልም!',
          },
          room=request.sid,
      )
      return

    owns_card = any(
        int(c.get('card_id')) == card_id and str(c.get('user_id')) == user_id
        for c in sold_cards_in_round
    )

    if not owns_card and card_id not in taken_cards_global:
      return

    try:
      user = User.query.filter_by(user_id=user_id).with_for_update().first()
      new_bal = None
      if user and owns_card:
        user.balance = round(float(user.balance or 0.0) + CARD_PRICE, 2)
        db.session.commit()
        new_bal = float(user.balance)

      if card_id in taken_cards_global:
        taken_cards_global.remove(card_id)

      sold_cards_in_round[:] = [
          c for c in sold_cards_in_round if int(c.get('card_id')) != card_id
      ]

      taken_copy = list(taken_cards_global)
      timer_copy = game_timer
      sold_count_copy = len(sold_cards_in_round)
    except Exception as e:
      db.session.rollback()
      print('Unselect card error:', e)
      return

  socketio.emit(
      'card_unselected',
      {
          'success': True,
          'user_id': user_id,
          'card_id': card_id,
          'new_balance': new_bal,
      },
  )
  socketio.emit('update_selected_cards', {'taken_cards': taken_copy})
  socketio.emit(
      'timer_update',
      {'time_left': timer_copy, 'sold_count': sold_count_copy},
  )


def generate_bingo_matrix(seed_val):
  try:
    seed_int = int(seed_val)
    if seed_int < 1:
      seed_int = 1
    elif seed_int > 500:
      seed_int = 500
  except Exception:
    seed_int = 1

  card_rng = random.Random(seed_int)

  b = card_rng.sample(range(1, 16), 5)
  i = card_rng.sample(range(16, 31), 5)
  n = card_rng.sample(range(31, 46), 4)
  n.insert(2, 'FREE')
  g = card_rng.sample(range(46, 61), 5)
  o = card_rng.sample(range(61, 76), 5)

  matrix = []
  for row in range(5):
    matrix.append([b[row], i[row], n[row], g[row], o[row]])
  return matrix


def format_bingo_ball(ball_num):
  try:
    num = int(ball_num)
    if 1 <= num <= 15:
      return f'B-{num}'
    elif 16 <= num <= 30:
      return f'I-{num}'
    elif 31 <= num <= 45:
      return f'N-{num}'
    elif 46 <= num <= 60:
      return f'G-{num}'
    elif 61 <= num <= 75:
      return f'O-{num}'
    return str(num)
  except Exception:
    return str(ball_num)


def get_winning_cells(matrix, current_drawn_balls):
  """በካርቴላው ውስጥ ቢንጎ ያስመዘገቡ ሴሎችን [r, c] ዝርዝር ይመልሳል።"""
  if not matrix or len(matrix) != 5:
    return []
  drawn_set = {int(b) for b in (current_drawn_balls or [])}
  marked = [[False] * 5 for _ in range(5)]

  for r in range(5):
    for c in range(5):
      val = matrix[r][c]
      if val == 'FREE':
        marked[r][c] = True
      else:
        try:
          if int(val) in drawn_set:
            marked[r][c] = True
        except Exception:
          pass

  for r in range(5):
    if all(marked[r][c] for c in range(5)):
      return [[r, c] for c in range(5)]

  for c in range(5):
    if all(marked[r][c] for r in range(5)):
      return [[r, c] for r in range(5)]

  if all(marked[i][i] for i in range(5)):
    return [[i, i] for i in range(5)]

  if all(marked[i][4 - i] for i in range(5)):
    return [[i, 4 - i] for i in range(5)]

  if (
      marked[0][0]
      and marked[0][4]
      and marked[4][0]
      and marked[4][4]
  ):
    return [[0, 0], [0, 4], [4, 0], [4, 4]]

  return []


def _delayed_finalize_winners():
  socketio.sleep(5.0)
  finalize_round_winners()


def finalize_round_winners():
  global game_active, round_winners, sold_cards_in_round, drawn_balls, taken_cards_global, winner_finalize_scheduled
  with app.app_context():
    with winner_lock:
      winner_finalize_scheduled = False
      if not round_winners:
        return
      winners_snapshot = list(round_winners)
      round_winners = []

    with state_lock:
      sold_count_snapshot = len(sold_cards_in_round)
      drawn_snapshot = list(drawn_balls)
      game_active = False
      sold_cards_in_round = []
      drawn_balls = []
      taken_cards_global = []
      round_finished_event.set()

    last_drawn_ball = drawn_snapshot[-1] if drawn_snapshot else None
    formatted_closing_ball = (
        format_bingo_ball(last_drawn_ball) if last_drawn_ball else 'N/A'
    )

    total_pool = sold_count_snapshot * CARD_PRICE
    total_prize = max(round(total_pool * 0.90, 2), 8.0)

    num_winners = len(winners_snapshot)
    prize_per_winner = round(total_prize / num_winners, 2)

    winner_details = []

    try:
      for winner in winners_snapshot:
        uid = winner['user_id']
        cid = winner['card_id']
        w_ball = winner.get('winning_ball') or formatted_closing_ball

        user = User.query.filter_by(user_id=uid).with_for_update().first()
        if user:
          user.balance = round(float(user.balance or 0.0) + float(prize_per_winner), 2)
          full_name = user.full_name or f'ተጫዋች {uid}'
          new_bal = float(user.balance)
        else:
          full_name = f'ተጫዋች {uid}'
          new_bal = None

        matrix = generate_bingo_matrix(cid)
        win_cells = get_winning_cells(matrix, drawn_snapshot)

        winner_details.append({
            'user_id': uid,
            'winner_name': full_name,
            'card_id': cid,
            'card_matrix': matrix,
            'winning_cells': win_cells,
            'drawn_balls': drawn_snapshot,
            'prize': prize_per_winner,
            'winning_ball': w_ball,
            'closed_msg': f'አሸናፊው {full_name} በቁጥር {w_ball} ተዘግቷል!',
            '_new_balance': new_bal,
        })

      db.session.commit()
    except Exception as e:
      db.session.rollback()
      print('Finalize winners DB error:', e)

    for w_item in winner_details:
      if w_item.get('_new_balance') is not None:
        socketio.emit(
            'balance_update',
            {'user_id': w_item['user_id'], 'balance': w_item['_new_balance']},
        )
      w_item.pop('_new_balance', None)

    winners_names = ', '.join([w['winner_name'] for w in winner_details])
    closing_summary = (
        f'🏆 አሸናፊው {winners_names} በቁጥር {formatted_closing_ball} ተዘግቷል!'
    )

    send_telegram_notification(
        f'🏆 *ቢንጎ አሸናፊ(ዎች) ተገኙ!*\n'
        f'- አሸናፊዎች: `{winners_names}`\n'
        f'- የተዘጋበት ቁጥር: *{formatted_closing_ball}*\n'
        f'- የሰው ብዛት: {num_winners}\n'
        f'- የነፍስ ወከፍ ድርሻ: {prize_per_winner} ብር'
    )

    socketio.emit(
        'winner_announced',
        {
            'winners': winner_details,
            'total_prize': total_prize,
            'prize_per_winner': prize_per_winner,
            'winner_count': num_winners,
            'closing_ball': formatted_closing_ball,
            'closing_message': closing_summary,
        },
    )
    socketio.emit('update_selected_cards', {'taken_cards': []})


@socketio.on('claim_bingo')
def handle_claim_bingo(data):
  global round_winners, winner_finalize_scheduled, invalid_claimed_cards

  user_id = str(data.get('user_id') or '').strip()
  if not user_id:
    return

  try:
    card_id = int(data.get('card_id'))
  except Exception:
    return

  with state_lock:
    active_copy = game_active
    balls_copy = list(drawn_balls)
    owns_card = any(
        int(c.get('card_id', -1)) == card_id and str(c.get('user_id')) == user_id
        for c in sold_cards_in_round
    )

  if not active_copy or not owns_card:
    return

  with winner_lock:
    if card_id in invalid_claimed_cards:
      emit(
          'bingo_error_response',
          {
              'msg': (
                  f'⚠️ ካርቴላ #{card_id} የተሳሳተ ቢንጎ በማለቱ በዚህ ዙር ታግዷል!'
              ),
              'card_id': card_id,
          },
          room=request.sid,
      )
      return

  official_matrix = generate_bingo_matrix(card_id)
  is_valid_win = len(get_winning_cells(official_matrix, balls_copy)) > 0

  if is_valid_win:
    should_schedule = False
    current_last_ball = (
        format_bingo_ball(balls_copy[-1]) if balls_copy else 'N/A'
    )
    with winner_lock:
      already_claimed = any(
          w['user_id'] == user_id and w['card_id'] == card_id
          for w in round_winners
      )
      if not already_claimed:
        round_winners.append({
            'user_id': user_id,
            'card_id': card_id,
            'winning_ball': current_last_ball,
        })

      if not winner_finalize_scheduled:
        winner_finalize_scheduled = True
        should_schedule = True

    if should_schedule:
      socketio.start_background_task(_delayed_finalize_winners)
  else:
    with winner_lock:
      invalid_claimed_cards.add(card_id)
    emit(
        'bingo_error_response',
        {
            'msg': (
                f'❌ የተሳሳተ ቢንጎ (False Bingo)! የካርቴላ #{card_id} ማሸነፊያ'
                ' መስፈርት አላሟላም። ካርቴላው እስከ ዙሩ ማብቂያ ታግዷል!'
            ),
            'card_id': card_id,
        },
        room=request.sid,
    )


@app.route('/')
def index():
  return render_template('index.html')


@app.route('/admin', methods=['GET'])
def admin_dashboard():
  if not is_admin_authenticated():
    return redirect(url_for('admin_login'))

  try:
    total_users = User.query.count() or 0
    active_users = User.query.filter_by(is_active=True).count() or 0

    revenue_result = (
        db.session.query(func.sum(Transaction.amount))
        .filter(
            Transaction.type == 'deposit',
            Transaction.status == 'completed',
        )
        .scalar()
    )
    total_revenue = float(revenue_result or 0.0)

    withdrawal_result = (
        db.session.query(func.sum(Transaction.amount))
        .filter(
            Transaction.type == 'withdrawal', Transaction.status == 'completed'
        )
        .scalar()
    )
    total_withdrawals = float(withdrawal_result or 0.0)

    total_profit = round(total_revenue * 0.25, 2)

    pending_deposits = Deposit.query.filter_by(status='Pending').all()
    pending_withdrawals = Transaction.query.filter_by(
        type='withdrawal', status='pending'
    ).all()

    password_resets = PasswordResetRequest.query.order_by(
        PasswordResetRequest.id.desc()
    ).all()
    tickets = SupportTicket.query.order_by(SupportTicket.id.desc()).all()
    users = User.query.order_by(User.id.desc()).all()

  except Exception as e:
    print('Admin Dashboard Error:', e)
    total_users = 0
    active_users = 0
    total_revenue = 0.0
    total_withdrawals = 0.0
    total_profit = 0.0
    pending_deposits = []
    pending_withdrawals = []
    password_resets = []
    tickets = []
    users = []

  return render_template(
      'admin.html',
      total_users=total_users,
      active_users=active_users,
      total_revenue=total_revenue,
      total_withdrawals=total_withdrawals,
      total_profit=total_profit,
      pending_deposits=pending_deposits,
      pending_withdrawals=pending_withdrawals,
      password_resets=password_resets,
      tickets=tickets,
      users=users,
  )


@app.route('/admin/users', methods=['GET'])
def admin_users():
  if not is_admin_authenticated():
    return redirect(url_for('admin_login'))

  status_filter = request.args.get('status', 'all')
  query = User.query

  if status_filter == 'active':
    query = query.filter_by(is_active=True)
  elif status_filter == 'suspended':
    query = query.filter_by(is_suspended=True)
  elif status_filter == 'kyc':
    query = query.filter_by(kyc_verified=True)

  users = query.all()
  return render_template(
      'admin_users.html', users=users, current_filter=status_filter
  )


@app.route('/admin/users/<user_id>/update-status', methods=['POST'])
def admin_update_user_status(user_id):
  if not is_admin_authenticated():
    return jsonify({'success': False, 'message': 'Unauthorized'}), 403

  data = request.get_json() or {}
  new_status = data.get('status')

  try:
    user = User.query.filter_by(user_id=user_id).first()
    if not user and str(user_id).isdigit():
      user = User.query.filter_by(id=int(user_id)).first()
    if not user:
      return jsonify({'success': False, 'message': 'ተጠቃሚው አልተገኘም'})

    if new_status == 'suspended':
      user.is_suspended = True
      user.is_active = False
    elif new_status == 'active':
      user.is_suspended = False
      user.is_active = True
    elif new_status == 'kyc_verify':
      user.kyc_verified = True

    db.session.commit()
    return jsonify({'success': True, 'message': 'የተጠቃሚው ስታተስ ተዘምኗል!'})
  except Exception as e:
    db.session.rollback()
    print('Update user status error:', e)
    return jsonify({'success': False, 'message': 'ስታተስ ማዘመን አልተቻለም!'})


@app.route('/admin/password-reset/<int:req_id>/action', methods=['POST'])
def admin_password_reset_action(req_id):
  if not is_admin_authenticated():
    return jsonify({'success': False, 'message': 'Unauthorized'}), 403

  data = request.get_json() or {}
  action = data.get('action')

  try:
    req_item = PasswordResetRequest.query.get(req_id)
    if not req_item:
      return jsonify({'success': False, 'message': 'ጥያቄው አልተገኘም'})

    if action == 'resolve':
      req_item.status = 'Resolved'
      db.session.commit()
      return jsonify({'success': True, 'message': 'ጥያቄው ተጠናቋል!'})
    elif action == 'delete':
      db.session.delete(req_item)
      db.session.commit()
      return jsonify({'success': True, 'message': 'ጥያቄው ተሰርዟል!'})

    return jsonify({'success': False, 'message': 'ልክ ያልሆነ እርምጃ'})
  except Exception as e:
    db.session.rollback()
    print('Password reset action error:', e)
    return jsonify({'success': False, 'message': 'ስህተት ተፈጥሯል!'})


@app.route('/admin/transaction/<int:tx_id>/action', methods=['POST'])
def admin_transaction_action(tx_id):
  if not is_admin_authenticated():
    return jsonify({'success': False, 'message': 'Unauthorized'}), 403

  data = request.get_json() or {}
  action = data.get('action') or request.form.get('action')

  try:
    tx = Transaction.query.filter_by(id=tx_id).with_for_update().first()
    if not tx:
      return jsonify({'success': False, 'message': 'ትራንዛክሽኑ አልተገኘም'})

    user = User.query.filter_by(user_id=tx.user_id).with_for_update().first()

    if action in ('approve', 'complete'):
      if tx.type == 'withdrawal':
        if tx.status == 'completed':
          return jsonify({'success': False, 'message': 'ትራንዛክሽኑ አስቀድሞ ጸድቋል!'})
        if tx.status == 'rejected':
          return jsonify({'success': False, 'message': 'ትራንዛክሽኑ ተሰርዟል/ተቀባይነት አላገኘም!'})
        tx.status = 'completed'
        db.session.commit()

        send_telegram_notification(
            f'✅ *ዊዝድሮ ጥያቄ ጸደቀ*\n- ተጠቃሚ: `{tx.user_id}`\n- የተወጣው'
            f' መጠን: *{tx.amount} ብር*'
        )
        return jsonify({'success': True, 'message': 'ትራንዛክሽኑ ጸድቋል!'})

      elif tx.type == 'deposit':
        if tx.status == 'completed':
          return jsonify({'success': False, 'message': 'ትራንዛክሽኑ አስቀድሞ ጸድቋል!'})
        tx.status = 'completed'
        new_bal = None
        if user:
          user.balance = round(float(user.balance or 0.0) + float(tx.amount), 2)
          new_bal = float(user.balance)
        db.session.commit()

        if new_bal is not None:
          socketio.emit(
              'balance_update',
              {'user_id': tx.user_id, 'balance': new_bal},
          )
        return jsonify({'success': True, 'message': 'ትራንዛክሽኑ ጸድቋል!'})

    elif action in ('reject', 'delete'):
      if tx.status == 'rejected':
        return jsonify({'success': False, 'message': 'ትራንዛክሽኑ አስቀድሞ ተሰርዟል!'})
      new_bal = None
      if tx.type == 'withdrawal' and tx.status == 'pending' and user:
        user.balance = round(float(user.balance or 0.0) + float(tx.amount), 2)
        new_bal = float(user.balance)

      tx.status = 'rejected'
      db.session.commit()

      if new_bal is not None:
        socketio.emit(
            'balance_update',
            {'user_id': tx.user_id, 'balance': new_bal},
        )
      return jsonify({'success': True, 'message': 'ትራንዛክሽኑ ተሰርዟል!'})

    return jsonify({'success': False, 'message': 'ልክ ያልሆነ እርምጃ'})
  except Exception as e:
    db.session.rollback()
    print('Admin transaction action error:', e)
    return jsonify({'success': False, 'message': 'የዳታቤዝ ስህተት አጋጥሟል!'})


@app.route('/admin/broadcast', methods=['POST'])
def admin_broadcast_api():
  if not is_admin_authenticated():
    return jsonify({'success': False, 'message': 'Unauthorized'}), 403

  message = request.form.get('message', '')
  media_file = request.files.get('media')

  if not message and not media_file:
    return (
        jsonify({
            'success': False,
            'message': 'እባክዎ የመልዕክት ጽሁፍ ወይም ፋይል ያስገቡ!',
        }),
        400,
    )

  try:
    if message:
      socketio.emit('receive_broadcast', {'text': message})

    if TELEGRAM_BOT_TOKEN:
      all_users = User.query.all()

      for u in all_users:
        chat_id = u.user_id

        if not chat_id or not str(chat_id).isdigit():
          continue

        try:
          if media_file:
            media_file.seek(0)
            file_data = media_file.read()
            media_file.seek(0)

            filename = media_file.filename.lower() if media_file.filename else ''

            if filename.endswith(('.mp4', '.mov', '.avi', '.mkv', '.webm')):
              requests.post(
                  f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVideo',
                  data={
                      'chat_id': chat_id,
                      'caption': message,
                      'parse_mode': 'Markdown',
                  },
                  files={
                      'video': (
                          media_file.filename,
                          file_data,
                          media_file.content_type,
                      )
                  },
                  timeout=15,
              )
            else:
              requests.post(
                  f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto',
                  data={
                      'chat_id': chat_id,
                      'caption': message,
                      'parse_mode': 'Markdown',
                  },
                  files={
                      'photo': (
                          media_file.filename,
                          file_data,
                          media_file.content_type,
                      )
                  },
                  timeout=15,
              )
          else:
            requests.post(
                f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
                json={
                    'chat_id': chat_id,
                    'text': message,
                    'parse_mode': 'Markdown',
                },
                timeout=5,
            )
        except Exception as ex:
          print(f'Telegram broadcast error for user {chat_id}: {ex}')

    return (
        jsonify({
            'success': True,
            'message': 'ብሮድካስቱ በቴሌግራም እና በዌብሳይት በተሳካ ሁኔታ ተልኳል!',
        }),
        200,
    )

  except Exception as e:
    print('Broadcast Route Error:', e)
    return (
        jsonify({'success': False, 'message': 'የብሮድካስት ስህተት አጋጥሟል!'}),
        500,
    )


@app.route('/admin/logout', methods=['GET'])
def admin_logout():
  session.pop('admin_logged', None)
  session.pop('is_admin', None)
  flash('ከአድሚን ፓነል ውጣዋል!', 'success')
  return redirect(url_for('admin_login'))


@app.route('/admin-login', methods=['GET', 'POST'])
def admin_login():
  error_msg = None
  if request.method == 'POST':
    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''

    if ADMIN_SECRET_PASSWORD and hmac.compare_digest(password, ADMIN_SECRET_PASSWORD) and (
        username == 'admin' or username == 'Biruk'
    ):
      session['admin_logged'] = True
      session['is_admin'] = True
      return redirect(url_for('admin_dashboard'))
    else:
      error_msg = 'የተሳሳተ መግቢያ ስም ወይም የይለፍ ቃል!'

  return render_template('admin_login.html', error_msg=error_msg)


if __name__ == '__main__':
  port = int(os.environ.get('PORT', 10000))
  socketio.run(app, host='0.0.0.0', port=port)
