from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime
from database import Base


class Request(Base):
    __tablename__ = "requests"

    id = Column(Integer, primary_key=True, index=True)
    token = Column(String, unique=True, index=True, nullable=False)
    name = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    machine = Column(String, nullable=False)
    address = Column(String, nullable=False)
    description = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    status = Column(String, default="new")

    attachments = relationship("Attachment", back_populates="request",
                               cascade="all, delete-orphan")
    messages = relationship("Message", back_populates="request",
                            cascade="all, delete-orphan",
                            order_by="Message.created_at")
    review = relationship("Review", back_populates="request",
                          uselist=False, cascade="all, delete-orphan")


class Attachment(Base):
    __tablename__ = "attachments"

    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(Integer, ForeignKey("requests.id"), nullable=False)
    message_id = Column(Integer, ForeignKey("messages.id"), nullable=True)
    filename = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.now)

    request = relationship("Request", back_populates="attachments")


class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(Integer, ForeignKey("requests.id"), nullable=False)
    sender = Column(String, nullable=False)
    text = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, default=datetime.now)

    request = relationship("Request", back_populates="messages")
    attachments = relationship("Attachment",
                               primaryjoin="Message.id == foreign(Attachment.message_id)",
                               cascade="all, delete-orphan",
                               overlaps="attachments")


class Review(Base):
    __tablename__ = "reviews"

    id = Column(Integer, primary_key=True, index=True)
    request_id = Column(Integer, ForeignKey("requests.id"), nullable=False, unique=True)
    name = Column(String, nullable=False)          # имя клиента (для отображения)
    rating = Column(Integer, nullable=False, default=5)  # 1–5 звёзд
    text = Column(Text, nullable=False)
    approved = Column(Boolean, default=True)       # можно скрыть с главной
    created_at = Column(DateTime, default=datetime.now)

    request = relationship("Request", back_populates="review")