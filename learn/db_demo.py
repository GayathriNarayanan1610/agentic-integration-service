import asyncio
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy import select

class Base(DeclarativeBase): pass

class Ticket(Base):
    __tablename__ = "tickets_demo"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    subject: Mapped[str] = mapped_column()

engine = create_async_engine("postgresql+asyncpg://postgres:postgres@localhost:5432/agentic")
Session = async_sessionmaker(engine, expire_on_commit=False)

async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with Session() as s:
        s.add(Ticket(subject="Login fails"))
        await s.commit()
        rows = (await s.execute(select(Ticket))).scalars().all()
        print([(t.id, t.subject)] for t in rows)

asyncio.run(main())