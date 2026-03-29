from datetime import datetime, timedelta

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash


db = SQLAlchemy()


class TimestampMixin:
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
        nullable=False,
    )


class User(UserMixin, TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(32), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    bio = db.Column(db.String(255), default="", nullable=False)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)

    owned_rooms = db.relationship(
        "Room",
        backref="owner",
        cascade="all, delete-orphan",
        foreign_keys="Room.owner_id",
    )
    sessions = db.relationship(
        "UserSession",
        backref="user",
        cascade="all, delete-orphan",
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def display_name(self):
        return self.username if not self.is_deleted else "Deleted user"


class UserSession(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    session_token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    browser_label = db.Column(db.String(255), nullable=False)
    ip_address = db.Column(db.String(64), nullable=False)
    last_seen_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(
        db.DateTime,
        default=lambda: datetime.utcnow() + timedelta(days=30),
        nullable=False,
    )
    is_current = db.Column(db.Boolean, default=False, nullable=False)


class PasswordResetToken(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime)

    user = db.relationship("User")

    @property
    def is_valid(self):
        return self.used_at is None and self.expires_at > datetime.utcnow()


class Room(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False, index=True)
    description = db.Column(db.String(255), default="", nullable=False)
    is_private = db.Column(db.Boolean, default=False, nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    memberships = db.relationship(
        "RoomMembership",
        backref="room",
        cascade="all, delete-orphan",
    )
    bans = db.relationship(
        "RoomBan",
        backref="room",
        cascade="all, delete-orphan",
    )
    invites = db.relationship(
        "RoomInvite",
        backref="room",
        cascade="all, delete-orphan",
    )
    messages = db.relationship(
        "Message",
        backref="room",
        cascade="all, delete-orphan",
        foreign_keys="Message.room_id",
    )


class RoomMembership(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    role = db.Column(db.String(16), default="member", nullable=False)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    last_read_message_id = db.Column(db.Integer, db.ForeignKey("message.id"))

    user = db.relationship("User", backref="room_memberships")

    __table_args__ = (db.UniqueConstraint("room_id", "user_id", name="uq_room_membership"),)


class RoomBan(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    banner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    reason = db.Column(db.String(255), default="", nullable=False)

    banned_user = db.relationship("User", foreign_keys=[user_id])
    banner = db.relationship("User", foreign_keys=[banner_id])

    __table_args__ = (db.UniqueConstraint("room_id", "user_id", name="uq_room_ban"),)


class RoomInvite(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), nullable=False, index=True)
    inviter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    invitee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    status = db.Column(db.String(16), default="pending", nullable=False)

    inviter = db.relationship("User", foreign_keys=[inviter_id])
    invitee = db.relationship("User", foreign_keys=[invitee_id])

    __table_args__ = (db.UniqueConstraint("room_id", "invitee_id", name="uq_room_invite"),)


class Friendship(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    addressee_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    status = db.Column(db.String(16), default="pending", nullable=False)
    note = db.Column(db.String(255), default="", nullable=False)
    responded_at = db.Column(db.DateTime)

    requester = db.relationship("User", foreign_keys=[requester_id])
    addressee = db.relationship("User", foreign_keys=[addressee_id])

    __table_args__ = (
        db.UniqueConstraint("requester_id", "addressee_id", name="uq_friend_request_direction"),
    )


class UserBlock(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    blocker_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    blocked_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)

    blocker = db.relationship("User", foreign_keys=[blocker_id])
    blocked = db.relationship("User", foreign_keys=[blocked_id])

    __table_args__ = (db.UniqueConstraint("blocker_id", "blocked_id", name="uq_user_block"),)


class DirectThread(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    created_by_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    frozen_at = db.Column(db.DateTime)

    participants = db.relationship(
        "DirectParticipant",
        backref="thread",
        cascade="all, delete-orphan",
    )
    messages = db.relationship(
        "Message",
        backref="direct_thread",
        cascade="all, delete-orphan",
        foreign_keys="Message.direct_thread_id",
    )

    creator = db.relationship("User")


class DirectParticipant(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    thread_id = db.Column(db.Integer, db.ForeignKey("direct_thread.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    last_read_message_id = db.Column(db.Integer, db.ForeignKey("message.id"))

    user = db.relationship("User")

    __table_args__ = (db.UniqueConstraint("thread_id", "user_id", name="uq_direct_participant"),)


class Message(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("room.id"), index=True)
    direct_thread_id = db.Column(db.Integer, db.ForeignKey("direct_thread.id"), index=True)
    author_id = db.Column(db.Integer, db.ForeignKey("user.id"), index=True)
    author_username = db.Column(db.String(32), nullable=False)
    body = db.Column(db.Text, default="", nullable=False)
    edited_at = db.Column(db.DateTime)
    reply_to_id = db.Column(db.Integer, db.ForeignKey("message.id"))

    reply_to = db.relationship("Message", remote_side=[id], uselist=False)
    attachments = db.relationship(
        "Attachment",
        backref="message",
        cascade="all, delete-orphan",
    )

    @property
    def is_direct(self):
        return self.direct_thread_id is not None


class Attachment(TimestampMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey("message.id"), nullable=False, index=True)
    storage_name = db.Column(db.String(255), unique=True, nullable=False)
    original_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(120), nullable=False)
    file_size = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.String(255), default="", nullable=False)
    is_image = db.Column(db.Boolean, default=False, nullable=False)
