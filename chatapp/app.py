
import os
import secrets
from collections import defaultdict
from datetime import datetime, timedelta

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from flask_socketio import SocketIO, emit, join_room
from sqlalchemy import and_, or_
from sqlalchemy.exc import OperationalError

from models import (
    Attachment,
    DirectParticipant,
    DirectThread,
    Friendship,
    Message,
    PasswordResetToken,
    Room,
    RoomBan,
    RoomInvite,
    RoomMembership,
    User,
    UserBlock,
    UserSession,
    db,
)
from storage_utils import delete_stored_file, ensure_upload_dirs, save_uploaded_file

app = Flask(__name__, instance_relative_config=True)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "classic-chat-demo-secret")
default_db_path = f"sqlite:///{os.path.join(app.instance_path, 'chat.db')}"
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("CHAT_DATABASE_URL", default_db_path)
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = os.path.join(app.root_path, "instance", "uploads")
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
os.makedirs(app.instance_path, exist_ok=True)

db.init_app(app)
socketio = SocketIO(app, manage_session=False, async_mode="threading")
login_manager = LoginManager(app)
login_manager.login_view = "login"

presence_registry = defaultdict(lambda: defaultdict(dict))
typing_registry = defaultdict(dict)
PLATFORM_ADMIN_USERNAMES = {"tonyecs"}


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


@app.template_filter("dt")
def format_datetime(value):
    return value.strftime("%Y-%m-%d %H:%M") if value else ""


def browser_label():
    return (request.user_agent.string or "Unknown browser")[:250]


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For")
    return forwarded.split(",")[0].strip() if forwarded else (request.remote_addr or "unknown")


def current_session_record():
    token = session.get("session_token")
    if not token or not current_user.is_authenticated:
        return None
    return UserSession.query.filter_by(session_token=token, user_id=current_user.id).first()


def create_session_for_user(user):
    token = secrets.token_hex(24)
    UserSession.query.filter_by(user_id=user.id).update({"is_current": False})
    db.session.add(
        UserSession(
            user_id=user.id,
            session_token=token,
            browser_label=browser_label(),
            ip_address=client_ip(),
            last_seen_at=datetime.utcnow(),
            expires_at=datetime.utcnow() + timedelta(days=30),
            is_current=True,
        )
    )
    db.session.commit()
    session.permanent = True
    session["session_token"] = token


def touch_current_session():
    if not current_user.is_authenticated:
        return
    record = current_session_record()
    if not record:
        logout_user()
        session.clear()
        return
    record.last_seen_at = datetime.utcnow()
    record.is_current = True
    UserSession.query.filter(
        UserSession.user_id == current_user.id,
        UserSession.id != record.id,
    ).update({"is_current": False})
    db.session.commit()


@app.before_request
def keep_session_alive():
    if current_user.is_authenticated:
        touch_current_session()


def prune_presence(user_id=None):
    now = datetime.utcnow()
    target_ids = [user_id] if user_id else list(presence_registry.keys())
    for uid in target_ids:
        browsers = presence_registry.get(uid, {})
        for browser_id in list(browsers.keys()):
            tabs = browsers[browser_id]
            for tab_id in list(tabs.keys()):
                if (now - tabs[tab_id]["last_seen"]).total_seconds() > 75:
                    tabs.pop(tab_id, None)
            if not tabs:
                browsers.pop(browser_id, None)
        if not browsers:
            presence_registry.pop(uid, None)


def presence_status_for(user_id):
    prune_presence(user_id)
    browsers = presence_registry.get(user_id, {})
    if not browsers:
        return "offline"
    now = datetime.utcnow()
    any_active = False
    any_open = False
    for tabs in browsers.values():
        for tab in tabs.values():
            if (now - tab["last_seen"]).total_seconds() <= 75:
                any_open = True
            if (now - tab["last_active"]).total_seconds() <= 60:
                any_active = True
    if any_active:
        return "online"
    return "AFK" if any_open else "offline"


def emit_presence(user_id):
    socketio.emit("presence:update", {"user_id": user_id, "status": presence_status_for(user_id)}, broadcast=True)


def room_channel(room_id):
    return f"room:{room_id}"


def direct_channel(thread_id):
    return f"direct:{thread_id}"


def user_channel(user_id):
    return f"user:{user_id}"


def is_platform_admin(user=None):
    target = user or current_user
    return bool(getattr(target, "is_authenticated", False)) and target.username in PLATFORM_ADMIN_USERNAMES


def typing_key(chat_type, chat_id):
    return f"{chat_type}:{chat_id}"


def typing_channel(chat_type, chat_id):
    return room_channel(chat_id) if chat_type == "room" else direct_channel(chat_id)


def configured_sqlite_path():
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if not uri.startswith("sqlite:///"):
        return None
    path = uri.removeprefix("sqlite:///")
    return None if path == ":memory:" else path


def local_default_database():
    path = configured_sqlite_path()
    if not path:
        return False
    return os.path.abspath(path) == os.path.abspath(os.path.join(app.instance_path, "chat.db"))


def backup_and_reset_local_database():
    db.session.remove()
    db.engine.dispose()
    database_path = configured_sqlite_path()
    if not database_path or not os.path.exists(database_path):
        return None
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    backup_path = f"{database_path}.legacy-{timestamp}.bak"
    os.replace(database_path, backup_path)
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = f"{database_path}{suffix}"
        if os.path.exists(sidecar):
            os.remove(sidecar)
    return backup_path


def initialize_database():
    try:
        db.create_all()
        User.query.count()
    except OperationalError as exc:
        if not local_default_database():
            raise
        backup_path = backup_and_reset_local_database()
        print(f"Recovered incompatible local database after error: {exc}")
        if backup_path:
            print(f"Legacy database backed up to: {backup_path}")
        db.create_all()
    seed_demo_data()


def room_membership(room_id, user_id=None):
    target_user_id = user_id or current_user.id
    return RoomMembership.query.filter_by(room_id=room_id, user_id=target_user_id).first()


def room_ban(room_id, user_id):
    return RoomBan.query.filter_by(room_id=room_id, user_id=user_id).first()


def ensure_room_access(room):
    if is_platform_admin():
        return True
    if room.owner_id == current_user.id:
        return room_membership(room.id) or True
    membership = room_membership(room.id)
    if not membership:
        abort(403)
    return membership


def is_room_admin(room, user_id=None):
    target_user_id = user_id or current_user.id
    if user_id is None and is_platform_admin():
        return True
    if user_id is not None:
        user = User.query.get(user_id)
        if user and user.username in PLATFORM_ADMIN_USERNAMES:
            return True
    if room.owner_id == target_user_id:
        return True
    membership = room_membership(room.id, user_id)
    return bool(membership) and membership.role == "admin"


def ordered_friendship(user_a, user_b):
    return Friendship.query.filter(
        or_(
            and_(Friendship.requester_id == user_a, Friendship.addressee_id == user_b),
            and_(Friendship.requester_id == user_b, Friendship.addressee_id == user_a),
        )
    ).first()

def are_friends(user_a, user_b):
    relation = ordered_friendship(user_a, user_b)
    return relation is not None and relation.status == "accepted"


def is_blocked(user_a, user_b):
    return UserBlock.query.filter(
        or_(
            and_(UserBlock.blocker_id == user_a, UserBlock.blocked_id == user_b),
            and_(UserBlock.blocker_id == user_b, UserBlock.blocked_id == user_a),
        )
    ).first() is not None


def get_direct_thread_for_users(user_a, user_b, create=False):
    thread = (
        DirectThread.query.join(DirectParticipant)
        .filter(DirectParticipant.user_id.in_([user_a, user_b]))
        .group_by(DirectThread.id)
        .having(db.func.count(DirectParticipant.id) == 2)
        .having(db.func.count(db.distinct(DirectParticipant.user_id)) == 2)
        .first()
    )
    if thread or not create:
        return thread
    thread = DirectThread(created_by_id=user_a)
    db.session.add(thread)
    db.session.flush()
    db.session.add(DirectParticipant(thread_id=thread.id, user_id=user_a))
    db.session.add(DirectParticipant(thread_id=thread.id, user_id=user_b))
    db.session.commit()
    return thread


def participant_for_thread(thread_id, user_id=None):
    return DirectParticipant.query.filter_by(thread_id=thread_id, user_id=user_id or current_user.id).first()


def serialize_attachment(attachment):
    return {
        "id": attachment.id,
        "name": attachment.original_name,
        "comment": attachment.comment,
        "size": attachment.file_size,
        "is_image": attachment.is_image,
        "download_url": url_for("download_attachment", attachment_id=attachment.id),
    }


def serialize_message(message):
    return {
        "id": message.id,
        "author_id": message.author_id,
        "author": message.author_username,
        "body": message.body,
        "edited": bool(message.edited_at),
        "edited_at": format_datetime(message.edited_at) if message.edited_at else "",
        "created_at": format_datetime(message.created_at),
        "reply_to": {
            "id": message.reply_to.id,
            "author": message.reply_to.author_username,
            "body": message.reply_to.body,
        } if message.reply_to else None,
        "attachments": [serialize_attachment(item) for item in message.attachments],
        "can_edit": message.author_id == current_user.id,
        "can_delete": message.author_id == current_user.id or (message.room_id and is_room_admin(message.room)),
    }


def history_query(chat_type, chat_id):
    if chat_type == "room":
        room = Room.query.get_or_404(chat_id)
        ensure_room_access(room)
        query = Message.query.filter_by(room_id=room.id)
    else:
        thread = DirectThread.query.get_or_404(chat_id)
        if not participant_for_thread(thread.id):
            abort(403)
        query = Message.query.filter_by(direct_thread_id=thread.id)
    return query.order_by(Message.id.desc())


def mark_chat_read(chat_type, chat_id):
    latest = history_query(chat_type, chat_id).first()
    if chat_type == "room":
        membership = room_membership(chat_id)
        if membership:
            membership.last_read_message_id = latest.id if latest else None
    else:
        participant = participant_for_thread(chat_id)
        if participant:
            participant.last_read_message_id = latest.id if latest else None
    db.session.commit()
    emit_unread_summary(current_user.id)


def unread_count_for_room(room, membership, user=None):
    target_user = user or current_user
    query = Message.query.filter_by(room_id=room.id)
    if membership and membership.last_read_message_id:
        query = query.filter(Message.id > membership.last_read_message_id)
    return query.filter(Message.author_id != target_user.id).count()


def unread_count_for_direct(thread, participant, user=None):
    target_user = user or current_user
    query = Message.query.filter_by(direct_thread_id=thread.id)
    if participant and participant.last_read_message_id:
        query = query.filter(Message.id > participant.last_read_message_id)
    return query.filter(Message.author_id != target_user.id).count()


def emit_unread_summary(user_id):
    user = User.query.get(user_id)
    if not user:
        return
    room_counts = {}
    for membership in user.room_memberships:
        room_counts[membership.room_id] = unread_count_for_room(membership.room, membership, user)
    direct_counts = {}
    for participant in DirectParticipant.query.filter_by(user_id=user.id).all():
        direct_counts[participant.thread_id] = unread_count_for_direct(participant.thread, participant, user)
    socketio.emit("unread:update", {"rooms": room_counts, "directs": direct_counts}, to=user_channel(user.id))


def remove_room_files(room):
    for message in room.messages:
        for attachment in message.attachments:
            delete_stored_file(app, attachment.storage_name)


def remove_message_files(message):
    for attachment in message.attachments:
        delete_stored_file(app, attachment.storage_name)


def validate_room_action(room, actor=None):
    actor_id = actor.id if actor else current_user.id
    if actor is None and is_platform_admin():
        return None
    if actor is not None and actor.username in PLATFORM_ADMIN_USERNAMES:
        return None
    if room.owner_id == actor_id:
        return room_membership(room.id, actor_id)
    membership = room_membership(room.id, actor_id)
    if not membership:
        abort(403)
    return membership


def can_send_direct_to(other_user_id):
    return are_friends(current_user.id, other_user_id) and not is_blocked(current_user.id, other_user_id)


def friendship_status_with(other_user_id):
    relation = ordered_friendship(current_user.id, other_user_id)
    if not relation:
        return "none"
    if relation.status == "accepted":
        return "friends"
    if relation.addressee_id == current_user.id:
        return "incoming"
    return "outgoing"


def friend_lists():
    accepted = []
    incoming = []
    outgoing = []
    relations = Friendship.query.filter(or_(Friendship.requester_id == current_user.id, Friendship.addressee_id == current_user.id)).all()
    for relation in relations:
        other = relation.addressee if relation.requester_id == current_user.id else relation.requester
        item = {"relation": relation, "user": other}
        if relation.status == "accepted":
            accepted.append(item)
        elif relation.addressee_id == current_user.id:
            incoming.append(item)
        else:
            outgoing.append(item)
    return accepted, incoming, outgoing


def build_sidebar_context(active_room_id=None, active_direct_id=None):
    my_rooms = []
    memberships = list(current_user.room_memberships)
    if is_platform_admin():
        seen = {}
        for room in Room.query.order_by(Room.name.asc()).all():
            seen[room.id] = room_membership(room.id, current_user.id)
            my_rooms.append({"room": room, "membership": seen[room.id], "unread": unread_count_for_room(room, seen[room.id]) if seen[room.id] else 0})
    else:
        owned_room_ids = set()
        for room in current_user.owned_rooms:
            membership = room_membership(room.id, current_user.id)
            if not membership:
                membership = RoomMembership(room_id=room.id, user_id=current_user.id, role="admin")
                db.session.add(membership)
                db.session.flush()
            my_rooms.append({"room": room, "membership": membership, "unread": unread_count_for_room(room, membership)})
            owned_room_ids.add(room.id)
        for membership in memberships:
            if membership.room_id in owned_room_ids:
                continue
            my_rooms.append({"room": membership.room, "membership": membership, "unread": unread_count_for_room(membership.room, membership)})
    my_rooms.sort(key=lambda item: item["room"].name.lower())
    accepted, incoming, outgoing = friend_lists()
    contacts = []
    for item in accepted:
        other = item["user"]
        thread = get_direct_thread_for_users(current_user.id, other.id, create=False)
        unread = unread_count_for_direct(thread, participant_for_thread(thread.id)) if thread else 0
        contacts.append({"user": other, "thread": thread, "unread": unread, "presence": presence_status_for(other.id)})
    contacts.sort(key=lambda item: item["user"].username.lower())
    active_room = Room.query.get(active_room_id) if active_room_id else None
    active_members = []
    if active_room and (room_membership(active_room.id) or is_platform_admin()):
        for membership in RoomMembership.query.filter_by(room_id=active_room.id).all():
            role = "owner" if active_room.owner_id == membership.user_id else membership.role
            can_manage = is_room_admin(active_room) and membership.user_id != current_user.id
            can_ban = can_manage and role != "owner" and (
                is_platform_admin() or current_user.id == active_room.owner_id or role != "admin"
            )
            can_toggle_admin = can_manage and role != "owner" and (
                is_platform_admin() or current_user.id == active_room.owner_id or role == "admin"
            )
            active_members.append(
                {
                    "user": membership.user,
                    "role": role,
                    "presence": presence_status_for(membership.user_id),
                    "can_ban": can_ban,
                    "can_toggle_admin": can_toggle_admin,
                }
            )
        role_rank = {"owner": 0, "admin": 1, "member": 2}
        presence_rank = {"online": 0, "AFK": 1, "offline": 2}
        active_members.sort(
            key=lambda item: (
                role_rank.get(item["role"], 9),
                presence_rank.get(item["presence"], 9),
                item["user"].username.lower(),
            )
        )
        for item in active_members:
            item["friendship_status"] = friendship_status_with(item["user"].id) if item["user"].id != current_user.id else "self"
            item["can_message"] = item["user"].id != current_user.id and can_send_direct_to(item["user"].id)
    return {
        "public_rooms": Room.query.filter_by(is_private=False).order_by(Room.name.asc()).all(),
        "my_rooms": my_rooms,
        "contacts": contacts,
        "pending_friend_requests": incoming,
        "sent_friend_requests": outgoing,
        "room_invites": RoomInvite.query.filter_by(invitee_id=current_user.id, status="pending").order_by(RoomInvite.created_at.desc()).all(),
        "blocked_users": UserBlock.query.filter_by(blocker_id=current_user.id).all(),
        "active_members": active_members,
        "active_room": active_room,
        "can_manage_active_room": bool(active_room) and is_room_admin(active_room),
        "active_direct": DirectThread.query.get(active_direct_id) if active_direct_id else None,
    }


@app.context_processor
def inject_shell_context():
    if not current_user.is_authenticated:
        return {"shell_sidebar": None}
    return {"shell_sidebar": build_sidebar_context()}


def chat_messages_for(active_room_id=None, active_direct_id=None):
    if active_room_id:
        room = Room.query.get_or_404(active_room_id)
        ensure_room_access(room)
        if room_membership(room.id):
            mark_chat_read("room", room.id)
        return room, None, Message.query.filter_by(room_id=room.id).order_by(Message.created_at.asc()).limit(50).all()
    if active_direct_id:
        thread = DirectThread.query.get_or_404(active_direct_id)
        if not participant_for_thread(thread.id):
            abort(403)
        mark_chat_read("direct", thread.id)
        return None, thread, Message.query.filter_by(direct_thread_id=thread.id).order_by(Message.created_at.asc()).limit(50).all()
    room = Room.query.filter_by(is_private=False).first()
    if room and room_membership(room.id):
        return chat_messages_for(active_room_id=room.id)
    return None, None, []

def notify_chat_message(message):
    payload = serialize_message(message)
    chat_type = "room" if message.room_id else "direct"
    chat_id = message.room_id or message.direct_thread_id
    typing_registry[typing_key(chat_type, chat_id)].pop(current_user.id, None)
    socketio.emit(
        "typing:update",
        {"chat_type": chat_type, "chat_id": chat_id, "users": []},
        to=typing_channel(chat_type, chat_id),
    )
    if message.room_id:
        socketio.emit("message:new", {"chat_type": "room", "chat_id": message.room_id, "message": payload}, to=room_channel(message.room_id))
        for membership in RoomMembership.query.filter_by(room_id=message.room_id).all():
            emit_unread_summary(membership.user_id)
    else:
        socketio.emit("message:new", {"chat_type": "direct", "chat_id": message.direct_thread_id, "message": payload}, to=direct_channel(message.direct_thread_id))
        for participant in DirectParticipant.query.filter_by(thread_id=message.direct_thread_id).all():
            emit_unread_summary(participant.user_id)


def save_attachments(files, comment):
    saved = []
    for uploaded in files:
        if not uploaded or not uploaded.filename:
            continue
        meta = save_uploaded_file(app, uploaded)
        if meta["is_image"] and meta["file_size"] > 3 * 1024 * 1024:
            delete_stored_file(app, meta["storage_name"])
            raise ValueError("Images must be 3 MB or smaller.")
        if meta["file_size"] > 20 * 1024 * 1024:
            delete_stored_file(app, meta["storage_name"])
            raise ValueError("Files must be 20 MB or smaller.")
        saved.append(Attachment(storage_name=meta["storage_name"], original_name=meta["original_name"], mime_type=meta["mime_type"], file_size=meta["file_size"], comment=comment or "", is_image=meta["is_image"]))
    return saved


@app.route("/")
def index():
    return redirect(url_for("chat" if current_user.is_authenticated else "login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not username or not email or not password:
            flash("All fields are required.", "error")
        elif User.query.filter_by(username=username).first():
            flash("Username is already taken.", "error")
        elif User.query.filter_by(email=email).first():
            flash("Email is already in use.", "error")
        else:
            user = User(username=username, email=email)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            create_session_for_user(user)
            flash("Your account is ready.", "success")
            return redirect(url_for("chat"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email, is_deleted=False).first()
        if not user or not user.check_password(password):
            flash("Invalid email or password.", "error")
        else:
            login_user(user)
            create_session_for_user(user)
            flash("Signed in successfully.", "success")
            return redirect(url_for("chat"))
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    record = current_session_record()
    if record:
        db.session.delete(record)
        db.session.commit()
    logout_user()
    session.clear()
    flash("Signed out from this browser session.", "success")
    return redirect(url_for("login"))


@app.route("/password-reset", methods=["GET", "POST"])
def password_reset_request():
    reset_link = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = User.query.filter_by(email=email, is_deleted=False).first()
        if user:
            token = PasswordResetToken(user_id=user.id, token=secrets.token_urlsafe(24), expires_at=datetime.utcnow() + timedelta(hours=1))
            db.session.add(token)
            db.session.commit()
            reset_link = url_for("password_reset", token=token.token)
        flash("If the account exists, a reset link has been generated for this demo app.", "success")
    return render_template("password_reset_request.html", reset_link=reset_link)


@app.route("/password-reset/<token>", methods=["GET", "POST"])
def password_reset(token):
    record = PasswordResetToken.query.filter_by(token=token).first_or_404()
    if not record.is_valid:
        flash("This reset link is no longer valid.", "error")
        return redirect(url_for("password_reset_request"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if not password:
            flash("Password is required.", "error")
        else:
            record.user.set_password(password)
            record.used_at = datetime.utcnow()
            db.session.commit()
            flash("Password updated. You can sign in now.", "success")
            return redirect(url_for("login"))
    return render_template("password_reset.html", token=token)


@app.route("/catalog")
@login_required
def catalog():
    search = request.args.get("q", "").strip()
    query = Room.query.filter_by(is_private=False)
    if search:
        query = query.filter(Room.name.ilike(f"%{search}%"))
    rooms = query.order_by(Room.name.asc()).all()
    return render_template("catalog.html", rooms=rooms, search=search, sidebar=build_sidebar_context())


@app.route("/chat")
@login_required
def chat():
    active_room_id = request.args.get("room", type=int)
    active_direct_id = request.args.get("direct", type=int)
    sidebar = build_sidebar_context(active_room_id, active_direct_id)
    active_room, active_direct, messages = chat_messages_for(active_room_id, active_direct_id)
    active_direct_other = None
    direct_can_send = False
    if active_direct:
        active_direct_other = next((item.user for item in active_direct.participants if item.user_id != current_user.id), None)
        direct_can_send = bool(active_direct_other) and not active_direct.frozen_at and can_send_direct_to(active_direct_other.id)
    if not active_room and not active_direct and sidebar["my_rooms"]:
        return redirect(url_for("chat", room=sidebar["my_rooms"][0]["room"].id))
    return render_template("chat.html", sidebar=sidebar, active_room=active_room, active_direct=active_direct, active_direct_other=active_direct_other, direct_can_send=direct_can_send, platform_admin=is_platform_admin(), messages=[serialize_message(message) for message in messages], active_chat_type="room" if active_room else "direct" if active_direct else None, active_chat_id=active_room.id if active_room else active_direct.id if active_direct else None)


@app.route("/account")
@login_required
def account():
    sessions = UserSession.query.filter_by(user_id=current_user.id).order_by(UserSession.last_seen_at.desc()).all()
    return render_template("account.html", sessions=sessions, sidebar=build_sidebar_context())


@app.route("/users/<int:user_id>")
@login_required
def user_profile(user_id):
    user = User.query.get_or_404(user_id)
    relation = ordered_friendship(current_user.id, user.id) if user.id != current_user.id else None
    block = UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=user.id).first() if user.id != current_user.id else None
    reverse_block = UserBlock.query.filter_by(blocker_id=user.id, blocked_id=current_user.id).first() if user.id != current_user.id else None
    thread = get_direct_thread_for_users(current_user.id, user.id, create=False) if user.id != current_user.id else None
    friendship_state = friendship_status_with(user.id) if user.id != current_user.id else "self"
    return render_template(
        "user_profile.html",
        profile_user=user,
        relation=relation,
        thread=thread,
        friendship_state=friendship_state,
        profile_presence=presence_status_for(user.id) if user.id != current_user.id else "online",
        is_blocked_by_me=block is not None,
        is_blocked_me=reverse_block is not None,
        can_message=user.id != current_user.id and can_send_direct_to(user.id),
        sidebar=build_sidebar_context(),
    )


@app.route("/account/password", methods=["POST"])
@login_required
def change_password():
    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")
    if not current_user.check_password(current_password):
        flash("Current password is incorrect.", "error")
        return redirect(f"{url_for('account', password_status='error', password_message='current')}#security")
    elif not new_password:
        flash("New password is required.", "error")
        return redirect(f"{url_for('account', password_status='error', password_message='empty')}#security")
    elif new_password != confirm_password:
        flash("New passwords do not match.", "error")
        return redirect(f"{url_for('account', password_status='error', password_message='mismatch')}#security")
    else:
        current_user.set_password(new_password)
        db.session.commit()
        flash("Password changed successfully.", "success")
        return redirect(f"{url_for('account', password_status='success')}#security")


@app.route("/account/delete", methods=["POST"])
@login_required
def delete_account():
    user = User.query.get_or_404(current_user.id)
    for room in list(user.owned_rooms):
        remove_room_files(room)
        db.session.delete(room)
    Message.query.filter_by(author_id=user.id).update({"author_id": None, "author_username": "Deleted user"}, synchronize_session=False)
    for relation in Friendship.query.filter(or_(Friendship.requester_id == user.id, Friendship.addressee_id == user.id)).all():
        db.session.delete(relation)
    for block in UserBlock.query.filter(or_(UserBlock.blocker_id == user.id, UserBlock.blocked_id == user.id)).all():
        db.session.delete(block)
    for membership in RoomMembership.query.filter_by(user_id=user.id).all():
        db.session.delete(membership)
    for invite in RoomInvite.query.filter(or_(RoomInvite.invitee_id == user.id, RoomInvite.inviter_id == user.id)).all():
        db.session.delete(invite)
    for participant in DirectParticipant.query.filter_by(user_id=user.id).all():
        participant.thread.frozen_at = datetime.utcnow()
        db.session.delete(participant)
    PasswordResetToken.query.filter_by(user_id=user.id).delete()
    UserSession.query.filter_by(user_id=user.id).delete()
    user.is_deleted = True
    user.email = f"deleted-{user.id}@example.invalid"
    user.username = f"deleted_{user.id}"
    user.bio = ""
    db.session.commit()
    logout_user()
    session.clear()
    flash("Your account and owned rooms were deleted.", "success")
    return redirect(url_for("login"))


@app.route("/account/session/<int:session_id>/revoke", methods=["POST"])
@login_required
def revoke_session(session_id):
    target = UserSession.query.filter_by(id=session_id, user_id=current_user.id).first_or_404()
    current_token = session.get("session_token")
    token = target.session_token
    db.session.delete(target)
    db.session.commit()
    if token == current_token:
        logout_user()
        session.clear()
        flash("Current session revoked.", "success")
        return redirect(url_for("login"))
    flash("Session revoked.", "success")
    return redirect(url_for("account"))

@app.route("/rooms", methods=["POST"])
@login_required
def create_room():
    name = request.form.get("name", "").strip()
    description = request.form.get("description", "").strip()
    is_private = request.form.get("visibility") == "private"
    if not name:
        flash("Room name is required.", "error")
    elif Room.query.filter_by(name=name).first():
        flash("Room name must be unique.", "error")
    else:
        room = Room(name=name, description=description, is_private=is_private, owner_id=current_user.id)
        db.session.add(room)
        db.session.flush()
        db.session.add(RoomMembership(room_id=room.id, user_id=current_user.id, role="admin"))
        db.session.commit()
        flash("Room created.", "success")
        return redirect(url_for("chat", room=room.id))
    return redirect(url_for("chat"))


@app.route("/rooms/<int:room_id>/join", methods=["POST"])
@login_required
def join_public_room(room_id):
    room = Room.query.get_or_404(room_id)
    if room.is_private:
        abort(403)
    if room_ban(room.id, current_user.id):
        flash("You are banned from that room.", "error")
        return redirect(url_for("catalog"))
    if not room_membership(room.id):
        db.session.add(RoomMembership(room_id=room.id, user_id=current_user.id, role="member"))
        db.session.commit()
    return redirect(url_for("chat", room=room.id))


@app.route("/rooms/<int:room_id>/leave", methods=["POST"])
@login_required
def leave_room(room_id):
    room = Room.query.get_or_404(room_id)
    membership = validate_room_action(room)
    if room.owner_id == current_user.id:
        flash("Owners cannot leave their own room. Delete it instead.", "error")
    else:
        db.session.delete(membership)
        db.session.commit()
        flash("Left the room.", "success")
    return redirect(url_for("chat"))


@app.route("/rooms/<int:room_id>/delete", methods=["POST"])
@login_required
def delete_room(room_id):
    room = Room.query.get_or_404(room_id)
    if room.owner_id != current_user.id and not is_platform_admin():
        abort(403)
    remove_room_files(room)
    db.session.delete(room)
    db.session.commit()
    flash("Room deleted permanently.", "success")
    return redirect(url_for("chat"))


@app.route("/rooms/<int:room_id>/invite", methods=["POST"])
@login_required
def invite_to_room(room_id):
    room = Room.query.get_or_404(room_id)
    if not is_room_admin(room):
        abort(403)
    username = request.form.get("username", "").strip()
    user = User.query.filter_by(username=username, is_deleted=False).first()
    if not user:
        flash("User not found.", "error")
    elif user.id == current_user.id:
        flash("You are already in this room.", "error")
    elif room_membership(room.id, user.id):
        flash("That user is already a member.", "error")
    elif room_ban(room.id, user.id):
        flash("That user is banned from this room.", "error")
    else:
        invite = RoomInvite.query.filter_by(room_id=room.id, invitee_id=user.id).first()
        if not invite:
            invite = RoomInvite(room_id=room.id, inviter_id=current_user.id, invitee_id=user.id)
            db.session.add(invite)
        else:
            invite.inviter_id = current_user.id
            invite.status = "pending"
        db.session.commit()
        flash(f"Invitation sent to {user.username}.", "success")
    return redirect(url_for("chat", room=room.id))


@app.route("/rooms/invites/<int:invite_id>/<action>", methods=["POST"])
@login_required
def respond_room_invite(invite_id, action):
    invite = RoomInvite.query.filter_by(id=invite_id, invitee_id=current_user.id).first_or_404()
    if action == "accept":
        if not room_membership(invite.room_id):
            db.session.add(RoomMembership(room_id=invite.room_id, user_id=current_user.id, role="member"))
        invite.status = "accepted"
        db.session.commit()
        flash(f"You joined #{invite.room.name}.", "success")
        return redirect(url_for("chat", room=invite.room_id))
    invite.status = "declined"
    db.session.commit()
    flash(f"Invitation to #{invite.room.name} declined.", "success")
    return redirect(url_for("chat"))


@app.route("/rooms/<int:room_id>/admins/<int:user_id>", methods=["POST"])
@login_required
def toggle_room_admin(room_id, user_id):
    room = Room.query.get_or_404(room_id)
    actor_membership = validate_room_action(room)
    if not is_platform_admin() and room.owner_id != current_user.id and actor_membership.role != "admin":
        abort(403)
    membership = RoomMembership.query.filter_by(room_id=room.id, user_id=user_id).first_or_404()
    if room.owner_id == user_id:
        flash("The owner is always an admin.", "error")
    elif not is_platform_admin() and current_user.id != room.owner_id and membership.role != "admin":
        flash("Admins can only remove admin status from other admins.", "error")
    else:
        membership.role = "member" if membership.role == "admin" else "admin"
        db.session.commit()
        flash("Admin list updated.", "success")
    return redirect(url_for("chat", room=room.id))


@app.route("/rooms/<int:room_id>/members/<int:user_id>/ban", methods=["POST"])
@login_required
def ban_room_member(room_id, user_id):
    room = Room.query.get_or_404(room_id)
    if not is_room_admin(room):
        abort(403)
    if user_id == current_user.id:
        flash("You cannot ban yourself from the room.", "error")
        return redirect(url_for("chat", room=room.id))
    if room.owner_id == user_id:
        flash("The owner cannot be banned.", "error")
        return redirect(url_for("chat", room=room.id))
    membership = RoomMembership.query.filter_by(room_id=room.id, user_id=user_id).first()
    if not membership:
        flash("That user is no longer a member of the room.", "error")
        return redirect(url_for("chat", room=room.id))
    if (
        membership.role == "admin"
        and not is_platform_admin()
        and current_user.id != room.owner_id
    ):
        flash("Only the room owner can ban another admin.", "error")
        return redirect(url_for("chat", room=room.id))
    if membership:
        db.session.delete(membership)
    RoomInvite.query.filter_by(room_id=room.id, invitee_id=user_id, status="pending").delete()
    if not room_ban(room.id, user_id):
        db.session.add(RoomBan(room_id=room.id, user_id=user_id, banner_id=current_user.id))
    db.session.commit()
    flash("User removed and banned from the room.", "success")
    return redirect(url_for("chat", room=room.id))


@app.route("/rooms/<int:room_id>/bans/<int:ban_id>/remove", methods=["POST"])
@login_required
def unban_room_member(room_id, ban_id):
    room = Room.query.get_or_404(room_id)
    if not is_room_admin(room):
        abort(403)
    ban = RoomBan.query.filter_by(id=ban_id, room_id=room.id).first_or_404()
    db.session.delete(ban)
    db.session.commit()
    flash("Ban removed.", "success")
    return redirect(url_for("chat", room=room.id))


@app.route("/friends/request", methods=["POST"])
@login_required
def send_friend_request():
    username = request.form.get("username", "").strip()
    note = request.form.get("note", "").strip()
    user = User.query.filter_by(username=username, is_deleted=False).first()
    if not user or user.id == current_user.id:
        flash("Select a valid user.", "error")
    elif is_blocked(current_user.id, user.id):
        flash("A block prevents contact with that user.", "error")
    else:
        relation = ordered_friendship(current_user.id, user.id)
        if relation and relation.status == "accepted":
            flash("You are already friends.", "error")
        elif relation and relation.status == "pending":
            flash("A request already exists.", "error")
        else:
            db.session.add(Friendship(requester_id=current_user.id, addressee_id=user.id, note=note))
            db.session.commit()
            flash("Friend request sent.", "success")
    return redirect(request.referrer or url_for("chat"))


@app.route("/friends/<int:relation_id>/<action>", methods=["POST"])
@login_required
def respond_friend_request(relation_id, action):
    relation = Friendship.query.filter_by(id=relation_id, addressee_id=current_user.id).first_or_404()
    if action == "accept":
        relation.status = "accepted"
        relation.responded_at = datetime.utcnow()
        db.session.commit()
        thread = get_direct_thread_for_users(relation.requester_id, relation.addressee_id, create=True)
        flash("Friend request accepted.", "success")
        return redirect(url_for("chat", direct=thread.id))
    db.session.delete(relation)
    db.session.commit()
    flash("Friend request declined.", "success")
    return redirect(url_for("chat"))


@app.route("/friends/<int:user_id>/remove", methods=["POST"])
@login_required
def remove_friend(user_id):
    relation = ordered_friendship(current_user.id, user_id)
    if relation:
        db.session.delete(relation)
        db.session.commit()
    flash("Friend removed.", "success")
    return redirect(url_for("chat"))


@app.route("/blocks/<int:user_id>", methods=["POST"])
@login_required
def block_user(user_id):
    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        abort(400)
    if not UserBlock.query.filter_by(blocker_id=current_user.id, blocked_id=user.id).first():
        db.session.add(UserBlock(blocker_id=current_user.id, blocked_id=user.id))
    relation = ordered_friendship(current_user.id, user.id)
    if relation:
        db.session.delete(relation)
    thread = get_direct_thread_for_users(current_user.id, user.id, create=False)
    if thread:
        thread.frozen_at = datetime.utcnow()
    db.session.commit()
    flash("User blocked. Direct messaging is frozen.", "success")
    return redirect(url_for("chat"))


@app.route("/blocks/<int:block_id>/remove", methods=["POST"])
@login_required
def unblock_user(block_id):
    block = UserBlock.query.filter_by(id=block_id, blocker_id=current_user.id).first_or_404()
    db.session.delete(block)
    db.session.commit()
    flash("User unblocked.", "success")
    return redirect(url_for("chat"))


@app.route("/direct/<int:user_id>/open", methods=["POST"])
@login_required
def open_direct_chat(user_id):
    user = User.query.get_or_404(user_id)
    if not can_send_direct_to(user.id):
        flash("Direct messaging requires friendship and no bans.", "error")
        return redirect(url_for("chat"))
    thread = get_direct_thread_for_users(current_user.id, user.id, create=True)
    return redirect(url_for("chat", direct=thread.id))

@app.route("/api/messages")
@login_required
def api_messages():
    chat_type = request.args.get("chat_type")
    chat_id = request.args.get("chat_id", type=int)
    before = request.args.get("before", type=int)
    query = history_query(chat_type, chat_id)
    if before:
        query = query.filter(Message.id < before)
    messages = query.limit(30).all()
    return jsonify([serialize_message(message) for message in reversed(messages)])


@app.route("/api/messages", methods=["POST"])
@login_required
def create_message():
    chat_type = request.form.get("chat_type")
    chat_id = request.form.get("chat_id", type=int)
    body = request.form.get("body", "")
    reply_to_id = request.form.get("reply_to_id", type=int)
    attachment_comment = request.form.get("attachment_comment", "").strip()
    if len(body.encode("utf-8")) > 3072:
        return jsonify({"error": "Message body exceeds 3 KB."}), 400
    if chat_type == "room":
        room = Room.query.get_or_404(chat_id)
        ensure_room_access(room)
        message = Message(room_id=room.id, author_id=current_user.id, author_username=current_user.username, body=body)
    else:
        thread = DirectThread.query.get_or_404(chat_id)
        if not participant_for_thread(thread.id):
            abort(403)
        other_id = next(item.user_id for item in thread.participants if item.user_id != current_user.id)
        if thread.frozen_at or not can_send_direct_to(other_id):
            return jsonify({"error": "This personal chat is frozen or unavailable."}), 400
        message = Message(direct_thread_id=thread.id, author_id=current_user.id, author_username=current_user.username, body=body)
    if reply_to_id:
        reply_to = Message.query.get(reply_to_id)
        if reply_to:
            message.reply_to = reply_to
    try:
        attachments = save_attachments(request.files.getlist("attachments"), attachment_comment)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not body.strip() and not attachments:
        return jsonify({"error": "Message or attachment required."}), 400
    db.session.add(message)
    db.session.flush()
    for attachment in attachments:
        attachment.message_id = message.id
        db.session.add(attachment)
    db.session.commit()
    notify_chat_message(message)
    return jsonify(serialize_message(message))


@app.route("/api/messages/<int:message_id>", methods=["PATCH"])
@login_required
def edit_message(message_id):
    message = Message.query.get_or_404(message_id)
    if message.author_id != current_user.id:
        abort(403)
    body = (request.get_json(silent=True) or {}).get("body", "")
    if len(body.encode("utf-8")) > 3072:
        return jsonify({"error": "Message body exceeds 3 KB."}), 400
    message.body = body
    message.edited_at = datetime.utcnow()
    db.session.commit()
    channel = room_channel(message.room_id) if message.room_id else direct_channel(message.direct_thread_id)
    socketio.emit("message:update", {"chat_type": "room" if message.room_id else "direct", "chat_id": message.room_id or message.direct_thread_id, "message": serialize_message(message)}, to=channel)
    return jsonify(serialize_message(message))


@app.route("/api/messages/<int:message_id>", methods=["DELETE"])
@login_required
def delete_message(message_id):
    message = Message.query.get_or_404(message_id)
    allowed = message.author_id == current_user.id or (message.room_id and is_room_admin(message.room))
    if not allowed:
        abort(403)
    room_id = message.room_id
    direct_id = message.direct_thread_id
    remove_message_files(message)
    db.session.delete(message)
    db.session.commit()
    socketio.emit("message:delete", {"chat_type": "room" if room_id else "direct", "chat_id": room_id or direct_id, "message_id": message_id}, to=room_channel(room_id) if room_id else direct_channel(direct_id))
    return jsonify({"ok": True})


@app.route("/api/chats/read", methods=["POST"])
@login_required
def mark_read():
    payload = request.get_json(silent=True) or {}
    mark_chat_read(payload.get("chat_type"), int(payload.get("chat_id")))
    return jsonify({"ok": True})


@app.route("/attachments/<int:attachment_id>")
@login_required
def download_attachment(attachment_id):
    attachment = Attachment.query.get_or_404(attachment_id)
    if attachment.message.room_id:
        ensure_room_access(attachment.message.room)
    elif not participant_for_thread(attachment.message.direct_thread_id):
        abort(403)
    return send_from_directory(app.config["UPLOAD_FOLDER"], attachment.storage_name, as_attachment=True, download_name=attachment.original_name)


@socketio.on("connect")
def socket_connect():
    if not current_user.is_authenticated:
        return False
    join_room(user_channel(current_user.id))
    if is_platform_admin():
        for room in Room.query.all():
            join_room(room_channel(room.id))
    else:
        for membership in RoomMembership.query.filter_by(user_id=current_user.id).all():
            join_room(room_channel(membership.room_id))
    for participant in DirectParticipant.query.filter_by(user_id=current_user.id).all():
        join_room(direct_channel(participant.thread_id))
    emit("presence:snapshot", {"self": current_user.id})
    emit_unread_summary(current_user.id)


@socketio.on("presence:heartbeat")
def presence_heartbeat(data):
    if not current_user.is_authenticated:
        return
    browser_id = data.get("browser_id")
    tab_id = data.get("tab_id")
    focused = bool(data.get("focused"))
    if not browser_id or not tab_id:
        return
    now = datetime.utcnow()
    tab = presence_registry[current_user.id][browser_id].get(tab_id, {})
    if focused or data.get("interaction"):
        tab["last_active"] = now
    else:
        tab.setdefault("last_active", now)
    tab["last_seen"] = now
    tab["focused"] = focused
    presence_registry[current_user.id][browser_id][tab_id] = tab
    emit_presence(current_user.id)


@socketio.on("presence:disconnect_tab")
def presence_disconnect_tab(data):
    if not current_user.is_authenticated:
        return
    browser_id = data.get("browser_id")
    tab_id = data.get("tab_id")
    presence_registry.get(current_user.id, {}).get(browser_id, {}).pop(tab_id, None)
    emit_presence(current_user.id)


@socketio.on("typing:update")
def typing_update(data):
    if not current_user.is_authenticated:
        return
    chat_type = data.get("chat_type")
    chat_id = data.get("chat_id")
    is_typing = bool(data.get("is_typing"))
    if chat_type not in {"room", "direct"} or not chat_id:
        return
    chat_id = int(chat_id)
    if chat_type == "room":
        room = Room.query.get_or_404(chat_id)
        ensure_room_access(room)
    else:
        thread = DirectThread.query.get_or_404(chat_id)
        if not participant_for_thread(thread.id):
            return
    key = typing_key(chat_type, chat_id)
    if is_typing:
        typing_registry[key][current_user.id] = current_user.username
    else:
        typing_registry[key].pop(current_user.id, None)
    active_users = [
        username
        for user_id, username in typing_registry[key].items()
        if user_id != current_user.id
    ]
    socketio.emit(
        "typing:update",
        {"chat_type": chat_type, "chat_id": chat_id, "users": active_users},
        to=typing_channel(chat_type, chat_id),
        include_self=False,
    )


def seed_demo_data():
    if User.query.count():
        return
    alice = User(username="alice", email="alice@example.com", bio="Community host")
    alice.set_password("password123")
    bob = User(username="bob", email="bob@example.com", bio="Always nearby")
    bob.set_password("password123")
    db.session.add_all([alice, bob])
    db.session.flush()
    lobby = Room(name="Lobby", description="Public welcome room", owner_id=alice.id, is_private=False)
    db.session.add(lobby)
    db.session.flush()
    db.session.add(RoomMembership(room_id=lobby.id, user_id=alice.id, role="admin"))
    db.session.add(RoomMembership(room_id=lobby.id, user_id=bob.id, role="member"))
    db.session.add(Friendship(requester_id=alice.id, addressee_id=bob.id, status="accepted", responded_at=datetime.utcnow()))
    thread = DirectThread(created_by_id=alice.id)
    db.session.add(thread)
    db.session.flush()
    db.session.add(DirectParticipant(thread_id=thread.id, user_id=alice.id))
    db.session.add(DirectParticipant(thread_id=thread.id, user_id=bob.id))
    db.session.add(Message(room_id=lobby.id, author_id=alice.id, author_username="alice", body="Welcome to Classic Chat."))
    db.session.add(Message(direct_thread_id=thread.id, author_id=bob.id, author_username="bob", body="Private chats open once you are friends."))
    db.session.commit()


if __name__ == "__main__":
    with app.app_context():
        ensure_upload_dirs(app)
        initialize_database()
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("DEBUG", "false").lower() in {"1", "true", "yes", "on"}
    socketio.run(app, host=host, port=port, debug=debug, allow_unsafe_werkzeug=True)
