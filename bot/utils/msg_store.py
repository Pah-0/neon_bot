import asyncio
import time

from sqlalchemy import (
    BigInteger,
    Index,
    LargeBinary,
    String,
    and_,
    delete,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from bot import base_msg, msg_store_lock
from bot.config import bot, conf
from bot.utils.events import Event
from bot.utils.log_utils import logger
from bot.utils.msg_utils import construct_event


class Base(DeclarativeBase):
    pass


class Message(Base):
    __tablename__ = "Wa_Message"
    __table_args__ = (
        Index("idx_chat_id", "chat_id", "timestamp"),
        Index("idx_chat_id_w_album_id", "chat_id", "timestamp", "album_id"),
        Index("idx_chat_w_id", "chat_id", "id", "timestamp"),
        Index("idx_chat_w_type", "chat_id", "timestamp", "type"),
        Index("idx_chat_w_revoke", "chat_id", "is_revoke", "timestamp"),
        Index("idx_chat_w_user", "chat_id", "timestamp", "user_id"),
        Index("idx_chat_w_visible_id", "chat_id", "id", "timestamp", "visible"),
    )
    _id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[str] = mapped_column(String(30))
    id: Mapped[str] = mapped_column(String(30))
    is_revoke: Mapped[bool]
    raw: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    revoked_id: Mapped[str | None] = mapped_column(String(30))
    album_id: Mapped[str | None] = mapped_column(String(30))
    timestamp: Mapped[int] = mapped_column(BigInteger)
    type: Mapped[str] = mapped_column(String(30))
    user_id: Mapped[str] = mapped_column(String(30))
    visible: Mapped[bool]

    def __repr__(self) -> str:
        return (
            f"Message(_id={self._id!r}, "
            f"chat_id={self.chat_id!r}, "
            f"id={self.id!r}, "
            f"is_revoke={self.is_revoke!r}, "
            f"raw={self.raw!r}, "
            f"revoked_id={self.revoked_id!r}, "
            f"album_id={self.album_id!r}, "
            f"timestamp={self.timestamp!r}, "
            f"type={self.type!r}, "
            f"user_id={self.user_id!r}, "
            f"visible={self.visible!r})"
        )


engine = create_async_engine(
    conf.MSG_STORE,
    pool_size=5,
    max_overflow=10,
    pool_timeout=30,
    connect_args={"timeout": 10},
)
async_session = async_sessionmaker(engine, expire_on_commit=False)


async def migrate_msg_store():
    """Widen the timestamp column of tables created when it was an Integer."""
    if engine.dialect.name != "postgresql":
        # sqlite integers are already 64-bit
        return
    async with engine.begin() as conn:
        columns = await conn.run_sync(
            lambda sync_conn: inspect(sync_conn).get_columns(Message.__tablename__)
        )
        col = next((c for c in columns if c["name"] == "timestamp"), None)
        if col and not isinstance(col["type"], BigInteger):
            await conn.execute(
                text(
                    f'ALTER TABLE "{Message.__tablename__}" '
                    "ALTER COLUMN timestamp TYPE BIGINT"
                )
            )


def load_proto(data: bytes):
    msg = base_msg()
    msg.ParseFromString(data)
    return msg


async def save_messages(msgs: [Event]):
    async with async_session() as session:
        items = [
            Message(
                chat_id=event.chat.id,
                id=event.id,
                is_revoke=event.is_revoke,
                raw=event.message.SerializeToString(),
                revoked_id=event.revoked_id,
                album_id=event.album_id,
                timestamp=event.timestamp,
                type=event.name,
                user_id=event.user.id,
                visible=(
                    bool(
                        (event.media or event.text)
                        and not (event.album or event.protocol or event.hd_parent_id)
                    )
                ),
            )
            for event in msgs
        ]
        async with session.begin():
            session.add_all(items)
        await session.commit()
    if hd_copies := [e for e in msgs if e.hd_parent_id and e.media]:
        await store_hd_copies(hd_copies)


async def store_hd_copies(events: [Event]):
    """
    Puts the media of HD copies in place of their SD messages' media, so the
    stored SD message (what replies point to) gives the HD file
    """
    async with async_session() as session:
        async with session.begin():
            for event in events:
                row = await session.scalar(
                    select(Message)
                    .where(
                        Message.chat_id == event.chat.id,
                        Message.id == event.hd_parent_id,
                    )
                    .order_by(Message.timestamp)
                    .limit(1)
                )
                if not row:
                    continue
                parent = load_proto(row.raw)
                field = next(
                    (
                        fd.name
                        for fd, _ in parent.Message.ListFields()
                        if fd.message_type == event.media.DESCRIPTOR
                    ),
                    None,
                )
                if not field:  # e.g. a view once SD message
                    continue
                sd = getattr(parent.Message, field)
                hd = type(event.media)()
                hd.CopyFrom(event.media)
                # Keep what was said with the SD message
                if hasattr(hd, "caption") and not hd.caption and sd.caption:
                    hd.caption = sd.caption
                if sd.HasField("contextInfo"):
                    hd.contextInfo.CopyFrom(sd.contextInfo)
                sd.CopyFrom(hd)
                row.raw = parent.SerializeToString()


async def get_messages(
    chat_ids: list | str,
    msg_ids: list | str | None = None,
    limit: int | None = None,
    visible=True,
) -> [Event]:
    try:
        await flush_messages()
        chat_ids = [chat_ids] if isinstance(chat_ids, str) else [*chat_ids]
        if msg_ids:
            msg_ids = [msg_ids] if isinstance(msg_ids, str) else [*msg_ids]
        async with async_session() as session:
            stmt = (
                select(Message)
                .where(
                    and_(
                        Message.chat_id.in_(chat_ids),
                        Message.id.in_(msg_ids),
                        Message.visible == visible,
                    )
                )
                .order_by(Message.timestamp.desc())
                .limit(limit)
                if msg_ids
                else select(Message)
                .where(Message.chat_id.in_(chat_ids), Message.visible == visible)
                .order_by(Message.timestamp.desc())
                .limit(limit)
            )
            results = (await session.scalars(stmt)).all()
        return [construct_event(load_proto(msg_data.raw)) for msg_data in results]
    except Exception:
        raise


async def get_messages_by_type(
    chat_ids: list | str, types: list | str, limit: int | None = None
) -> [Event]:
    try:
        await flush_messages()
        chat_ids = [chat_ids] if isinstance(chat_ids, str) else [*chat_ids]
        types = [types] if isinstance(types, str) else [*types]
        async with async_session() as session:
            stmt = (
                select(Message)
                .where(and_(Message.chat_id.in_(chat_ids), Message.type.in_(types)))
                .order_by(Message.timestamp.desc())
                .limit(limit)
            )
            results = (await session.scalars(stmt)).all()
        return [construct_event(load_proto(msg_data.raw)) for msg_data in results]
    except Exception:
        raise


async def get_deleted_message_ids(chat_ids, limit=None, user_ids=None) -> [str]:
    try:
        await flush_messages()
        chat_ids = [chat_ids] if isinstance(chat_ids, str) else [*chat_ids]
        if user_ids:
            user_ids = [user_ids] if isinstance(user_ids, str) else [*user_ids]
        async with async_session() as session:
            stmt = (
                select(Message)
                .where(
                    and_(
                        Message.chat_id.in_(chat_ids),
                        Message.user_id.in_(user_ids),
                        Message.is_revoke,
                    )
                )
                .order_by(Message.timestamp.desc())
                .limit(limit)
                if user_ids
                else select(Message)
                .where(Message.chat_id.in_(chat_ids), Message.is_revoke)
                .order_by(Message.timestamp.desc())
                .limit(limit)
            )
            results = (await session.scalars(stmt)).all()
        return [msg_data.revoked_id for msg_data in results]
    except Exception:
        raise


async def get_message_history(chat_id: str, msg_id: str) -> [Event]:
    """
    Every stored version of a message, oldest first: the original (if the
    bot received it) followed by each recorded edit. Edits are stored as
    protocol messages under their own id, so they are found by the edited
    message's id inside their raw protocol payload. HD copies sent as
    edits (see store_hd_copies) are not user edits and are skipped.
    """
    try:
        await flush_messages()
        async with async_session() as session:
            original = await session.scalar(
                select(Message)
                .where(
                    and_(
                        Message.chat_id == chat_id,
                        Message.id == msg_id,
                        Message.visible,
                    )
                )
                .order_by(Message.timestamp.asc())
                .limit(1)
            )
            original_raw = original.raw if original else None
            edit_rows = (
                await session.scalars(
                    select(Message)
                    .where(
                        and_(
                            Message.chat_id == chat_id,
                            Message.type == "protocolMessage",
                        )
                    )
                    .order_by(Message.timestamp.asc())
                )
            ).all()
            edit_raws = [row.raw for row in edit_rows]
        versions: [Event] = []
        if original_raw:
            versions.append(construct_event(load_proto(original_raw)))
        for raw in edit_raws:
            parsed = load_proto(raw)
            protocol = parsed.Message.protocolMessage
            if protocol.type != 14 or protocol.key.ID != msg_id:
                continue
            event = construct_event(parsed)
            if event.hd_parent_id:
                continue
            versions.append(event)
        return versions
    except Exception:
        raise


async def get_messages_by_album_id(
    chat_id: str, album_id: str, limit: int = 100
) -> [Event]:
    try:
        await flush_messages()
        chat_ids = [chat_id]
        album_ids = [album_id]
        async with async_session() as session:
            stmt = (
                select(Message)
                .where(
                    and_(Message.chat_id.in_(chat_ids), Message.album_id.in_(album_ids))
                )
                .order_by(Message.timestamp.desc())
                .limit(limit)
            )
            results = (await session.scalars(stmt)).all()
        return [construct_event(load_proto(msg_data.raw)) for msg_data in results]
    except Exception:
        raise


async def get_messages_between(chat_id: str, start_id: str, end_id: str) -> [Event]:
    try:
        await flush_messages()
        async with async_session() as session:
            stmt_start = select(Message.timestamp).where(
                and_(Message.chat_id == chat_id, Message.id == start_id)
            )
            stmt_end = select(Message.timestamp).where(
                and_(Message.chat_id == chat_id, Message.id == end_id)
            )
            ts_start = (await session.execute(stmt_start)).scalar()
            ts_end = (await session.execute(stmt_end)).scalar()
            if ts_start is None or ts_end is None:
                return []
            min_ts, max_ts = min(ts_start, ts_end), max(ts_start, ts_end)
            stmt = (
                select(Message)
                .where(
                    and_(
                        Message.chat_id == chat_id,
                        Message.visible,
                        Message.timestamp >= min_ts,
                        Message.timestamp <= max_ts,
                    )
                )
                .order_by(Message.timestamp.asc())
            )
            results = (await session.scalars(stmt)).all()
        return [construct_event(load_proto(msg_data.raw)) for msg_data in results]
    except Exception:
        raise


async def auto_save_msg():
    bot.auto_save_msg_is_running = True

    while True:
        if not bot.pending_saved_messages:
            try:
                await asyncio.wait_for(bot.flush_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                continue

        if len(bot.pending_saved_messages) < 10 and not bot.flush_event.is_set():
            try:
                await asyncio.wait_for(bot.flush_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

        if not bot.pending_saved_messages:
            bot.flush_event.clear()
            waiters, bot.flush_waiters = bot.flush_waiters[:], []
            for fut in waiters:
                if not fut.done():
                    fut.set_result(None)
            continue

        async with msg_store_lock:
            snapshot = bot.pending_saved_messages[:]
            bot.pending_saved_messages.clear()
            waiters = bot.flush_waiters[:]
            bot.flush_waiters.clear()
            bot.flush_event.clear()

            try:
                await save_messages(snapshot)
            except Exception as e:
                await logger(e)

        for fut in waiters:
            if not fut.done():
                fut.set_result(None)


async def flush_messages():
    """Trigger an immediate save and wait until it completes."""
    loop = asyncio.get_event_loop()
    fut = loop.create_future()
    bot.flush_waiters.append(fut)
    bot.flush_event.set()
    await fut


# Floor for conf.MSG_STORE_STALE: a too-small value (misconfigured, or meant
# to just mean "clean up old junk") shouldn't be able to wipe out messages
# that are still effectively current.
MIN_MSG_STORE_STALE = 86400  # 1 day

# Don't bother deleting until this many rows have actually piled up: with an
# hourly run, only a handful of messages cross the staleness cutoff each
# time, so without this every run does a small delete. Batching them up
# means cleanup runs (and logs) land every so often instead of every hour.
# ~200 rows/hr cross the cutoff on average, so 5000 lands roughly once a day.
MIN_CLEAN_COUNT = 5000


async def clean_stale_messages() -> int:
    """
    Delete messages older than conf.MSG_STORE_STALE seconds (floor:
    MIN_MSG_STORE_STALE), but only once at least MIN_CLEAN_COUNT of them
    have piled up.
    """
    stale_after = max(conf.MSG_STORE_STALE, MIN_MSG_STORE_STALE)
    # neonize stores message timestamps in milliseconds
    cutoff = int((time.time() - stale_after) * 1000)
    # One transaction for both: the count would otherwise autobegin one, and
    # a later session.begin() raises "A transaction is already begun".
    async with async_session() as session, session.begin():
        stale_count = await session.scalar(
            select(func.count()).select_from(Message).where(Message.timestamp < cutoff)
        )
        if not stale_count or stale_count < MIN_CLEAN_COUNT:
            return 0
        result = await session.execute(
            delete(Message).where(Message.timestamp < cutoff)
        )
        return result.rowcount or 0


async def auto_clean_msg(interval: int = 3600):
    if conf.MSG_STORE_STALE <= 0:
        return
    while True:
        try:
            async with msg_store_lock:
                count = await clean_stale_messages()
            if count:
                await logger(e=f"Cleaned {count} stale messages from msg store.")
        except Exception:
            await logger(Exception)
        await asyncio.sleep(interval)
