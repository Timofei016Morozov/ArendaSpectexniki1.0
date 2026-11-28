import os
import uuid
from datetime import datetime

from fastapi import (
    FastAPI, Request, UploadFile, File, Form, Depends,
    HTTPException, status
)
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from dotenv import load_dotenv

from database import Base, engine, SessionLocal
from models import Request as ReqModel, Message, Attachment, Review
from telegram_notify import send_telegram

load_dotenv()

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin")

Base.metadata.create_all(bind=engine)

app = FastAPI(title="Заказ спецтехники")
os.makedirs("uploads", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

templates = Jinja2Templates(directory="templates")

MAX_PHOTOS = 10
MAX_VIDEOS = 2
ALLOWED_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"}
ALLOWED_VIDEOS = {".mp4", ".mov", ".webm", ".avi", ".mkv"}
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 МБ

VIRTUAL_DESC = "Отзыв с главной"  # маркер виртуальных заявок


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_admin(request: Request):
    if request.cookies.get("admin") != "1":
        raise HTTPException(
            status_code=status.HTTP_303_SEE_OTHER,
            headers={"Location": "/login"}
        )


async def save_upload_file(file, db: Session, request_id: int,
                           message_id: int | None = None):
    """Сохраняет файл на диск и запись в БД. Возвращает Attachment или None."""
    try:
        if not file or not file.filename:
            return None

        ext = os.path.splitext(file.filename)[1].lower()

        if ext in ALLOWED_IMAGES:
            kind = "image"
        elif ext in ALLOWED_VIDEOS:
            kind = "video"
        else:
            print(f"[upload] пропущен — недопустимое расширение: {file.filename}")
            return None

        contents = await file.read()
        if not contents:
            return None
        if len(contents) > MAX_FILE_SIZE:
            print(f"[upload] пропущен — слишком большой: {file.filename}")
            return None

        filename = f"{uuid.uuid4().hex}{ext}"
        path = os.path.join("uploads", filename)
        with open(path, "wb") as f:
            f.write(contents)

        att = Attachment(
            request_id=request_id,
            message_id=message_id,
            filename=filename,
            kind=kind,
        )
        db.add(att)
        db.flush()
        print(f"[upload] сохранён {filename} ({kind}, {len(contents)} байт)")
        return att
    except Exception as e:
        print(f"[upload] ошибка: {e}")
        return None


def att_to_dict(a: Attachment):
    return {"id": a.id, "filename": a.filename, "kind": a.kind}


def msg_to_dict(m: Message):
    return {
        "id": m.id,
        "sender": m.sender,
        "text": m.text,
        "time": m.created_at.strftime("%H:%M"),
        "attachments": [att_to_dict(a) for a in m.attachments],
    }


# ---------- Главная ----------

@app.get("/", response_class=HTMLResponse)
def index(request: Request, db: Session = Depends(get_db)):
    reviews = (db.query(Review)
                 .filter(Review.approved == True)
                 .order_by(Review.created_at.desc())
                 .limit(12).all())
    return templates.TemplateResponse("index.html", {
        "request": request,
        "reviews": reviews,
    })


# ---------- Прайс-лист (публичная страница) ----------

@app.get("/price", response_class=HTMLResponse)
def price_page(request: Request):
    return templates.TemplateResponse("price.html", {"request": request})


# ---------- Всплывающий чат на главной ----------

@app.get("/my", response_class=HTMLResponse)
def my_requests(request: Request):
    """Страница поиска своих заявок по любому запросу."""
    return templates.TemplateResponse("my.html", {"request": request})


@app.post("/api/find-by-phone")
async def find_by_query(request: Request, db: Session = Depends(get_db)):
    """Ищет заявки по телефону, имени, адресу или технике."""
    data = await request.json()
    query = (data.get("phone") or data.get("query") or "").strip().lower()

    if len(query) < 2:
        return JSONResponse({"items": []})

    query_digits = "".join(ch for ch in query if ch.isdigit())

    all_reqs = (db.query(ReqModel)
                  .filter(ReqModel.description != VIRTUAL_DESC)
                  .order_by(ReqModel.created_at.desc()).all())

    matches = []
    for r in all_reqs:
        phone_digits = "".join(ch for ch in (r.phone or "") if ch.isdigit())

        hit = False
        # по цифрам телефона
        if query_digits and len(query_digits) >= 3:
            if query_digits in phone_digits or phone_digits.endswith(query_digits):
                hit = True
        # по имени / адресу / технике / описанию
        if not hit:
            haystack = f"{r.name} {r.address} {r.machine} {r.description}".lower()
            if query in haystack:
                hit = True

        if hit:
            matches.append({
                "id": r.id,
                "token": r.token,
                "name": r.name,
                "machine": r.machine,
                "address": r.address,
                "status": r.status,
                "created_at": r.created_at.strftime("%d.%m.%Y %H:%M"),
            })

    return JSONResponse({"items": matches[:30]})


# ---------- Создание заявки ----------

@app.post("/submit")
async def submit(
    name: str = Form(...),
    phone: str = Form(...),
    machine: str = Form(...),
    address: str = Form(...),
    description: str = Form(...),
    photos: list[UploadFile] = File(default=[]),
    videos: list[UploadFile] = File(default=[]),
    db: Session = Depends(get_db),
):
    if len(name) < 2 or len(phone) < 5 or len(description) < 5:
        return RedirectResponse("/?error=1", status_code=303)

    token = uuid.uuid4().hex[:12]

    new = ReqModel(
        token=token,
        name=name, phone=phone, machine=machine,
        address=address, description=description,
    )
    db.add(new)
    db.commit()
    db.refresh(new)

    # Первое сообщение
    msg = Message(request_id=new.id, sender="client",
                  text=f"Заявка: {machine}\nАдрес: {address}\n{description}")
    db.add(msg)
    db.commit()

    # Фото (до 10)
    for f in (photos or [])[:MAX_PHOTOS]:
        await save_upload_file(f, db, new.id)
    # Видео (до 2)
    for f in (videos or [])[:MAX_VIDEOS]:
        await save_upload_file(f, db, new.id)
    db.commit()

    # Telegram
    try:
        await send_telegram(
            f"🚜 <b>Новая заявка #{new.id}</b>\n"
            f"👤 {name}\n📞 {phone}\n"
            f"🏗 Техника: {machine}\n"
            f"📍 {address}\n📝 {description}"
        )
    except Exception as e:
        print(f"[telegram] ошибка: {e}")

    return RedirectResponse(f"/thanks/{token}", status_code=303)


# ---------- Страница «Спасибо + ссылка на чат и отзыв» ----------

@app.get("/thanks/{token}", response_class=HTMLResponse)
def thanks(token: str, request: Request, db: Session = Depends(get_db)):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("thanks.html", {
        "request": request, "r": r, "token": token
    })


# ---------- Чат клиента ----------

@app.get("/chat/{token}", response_class=HTMLResponse)
def chat_client(token: str, request: Request, db: Session = Depends(get_db)):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        return HTMLResponse("<h1>Заявка не найдена</h1>", status_code=404)
    request_atts = [a for a in r.attachments if a.message_id is None]
    return templates.TemplateResponse("chat_client.html", {
        "request": request, "r": r, "attachments": request_atts
    })


@app.get("/api/chat/{token}")
def chat_messages(token: str, after: int = 0, db: Session = Depends(get_db)):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        raise HTTPException(404)
    msgs = db.query(Message).filter(
        Message.request_id == r.id,
        Message.id > after,
    ).order_by(Message.created_at).all()
    return [msg_to_dict(m) for m in msgs]


@app.post("/api/chat/{token}")
async def chat_send_client(token: str, request: Request, db: Session = Depends(get_db)):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        raise HTTPException(404)

    form = await request.form()
    text = (form.get("text") or "").strip()
    photos = [f for f in form.getlist("photos") if getattr(f, "filename", None)]
    videos = [f for f in form.getlist("videos") if getattr(f, "filename", None)]

    if not text and not photos and not videos:
        raise HTTPException(400)

    msg = Message(request_id=r.id, sender="client", text=text)
    db.add(msg)
    db.commit()
    db.refresh(msg)

    for f in photos[:MAX_PHOTOS]:
        await save_upload_file(f, db, r.id, msg.id)
    for f in videos[:MAX_VIDEOS]:
        await save_upload_file(f, db, r.id, msg.id)
    db.commit()
    db.refresh(msg)

    if text:
        try:
            await send_telegram(f"💬 <b>{r.name}</b> (заявка #{r.id}):\n{text}")
        except Exception as e:
            print(f"[telegram] ошибка: {e}")

    return msg_to_dict(msg)


# ---------- Чат админа ----------

@app.get("/admin/chat/{req_id}", response_class=HTMLResponse)
def chat_admin(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if not r:
        return HTMLResponse("<h1>Заявка не найдена</h1>", status_code=404)
    request_atts = [a for a in r.attachments if a.message_id is None]
    return templates.TemplateResponse("chat_admin.html", {
        "request": request, "r": r, "attachments": request_atts
    })


@app.get("/api/admin/chat/{req_id}")
def admin_chat_messages(req_id: int, request: Request, after: int = 0,
                        db: Session = Depends(get_db)):
    check_admin(request)
    msgs = db.query(Message).filter(
        Message.request_id == req_id,
        Message.id > after,
    ).order_by(Message.created_at).all()
    return [msg_to_dict(m) for m in msgs]


@app.post("/api/admin/chat/{req_id}")
async def admin_chat_send(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if not r:
        raise HTTPException(404)

    form = await request.form()
    text = (form.get("text") or "").strip()
    photos = [f for f in form.getlist("photos") if getattr(f, "filename", None)]
    videos = [f for f in form.getlist("videos") if getattr(f, "filename", None)]

    if not text and not photos and not videos:
        raise HTTPException(400)

    msg = Message(request_id=r.id, sender="admin", text=text)
    db.add(msg)
    db.commit()
    db.refresh(msg)

    for f in photos[:MAX_PHOTOS]:
        await save_upload_file(f, db, r.id, msg.id)
    for f in videos[:MAX_VIDEOS]:
        await save_upload_file(f, db, r.id, msg.id)
    db.commit()
    db.refresh(msg)

    return msg_to_dict(msg)


# ---------- Публичные отзывы (с главной) ----------

@app.post("/api/review")
async def public_review(request: Request, db: Session = Depends(get_db)):
    """Публичная форма отзыва — создаёт заявку-заглушку + отзыв."""
    data = await request.json()
    name = (data.get("name") or "").strip()[:60]
    text = (data.get("text") or "").strip()
    rating = int(data.get("rating") or 5)
    rating = max(1, min(5, rating))

    if len(name) < 2 or len(text) < 5:
        return JSONResponse({"ok": False, "error": "Заполните имя и текст"})

    # Создаём виртуальную заявку (скрыта из админки)
    token = uuid.uuid4().hex[:12]
    fake = ReqModel(
        token=token, name=name, phone="-", machine="-",
        address="-", description=VIRTUAL_DESC,
        status="done",
    )
    db.add(fake)
    db.commit()
    db.refresh(fake)

    review = Review(
        request_id=fake.id, name=name,
        rating=rating, text=text, approved=True,
    )
    db.add(review)
    db.commit()

    return JSONResponse({
        "ok": True,
        "review": {
            "id": review.id,
            "name": review.name,
            "text": review.text,
            "rating": review.rating,
            "created_at": review.created_at.strftime("%d.%m.%Y"),
        }
    })


@app.get("/api/reviews")
def list_reviews(db: Session = Depends(get_db)):
    """Список одобренных отзывов для главной."""
    reviews = (db.query(Review)
                 .filter(Review.approved == True)
                 .order_by(Review.created_at.desc())
                 .limit(20).all())
    return [
        {
            "id": rv.id,
            "name": rv.name,
            "text": rv.text,
            "rating": rv.rating,
            "created_at": rv.created_at.strftime("%d.%m.%Y"),
        }
        for rv in reviews
    ]


# ---------- Отзывы по заявке ----------

@app.get("/review/{token}", response_class=HTMLResponse)
def review_page(token: str, request: Request, db: Session = Depends(get_db)):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        return HTMLResponse("<h1>Заявка не найдена</h1>", status_code=404)
    existing = r.review
    return templates.TemplateResponse("review.html", {
        "request": request, "r": r, "token": token, "existing": existing,
        "saved": request.query_params.get("saved") == "1",
    })


@app.post("/review/{token}")
async def review_save(
    token: str, request: Request, db: Session = Depends(get_db),
):
    r = db.query(ReqModel).filter(ReqModel.token == token).first()
    if not r:
        return RedirectResponse("/", status_code=303)

    form = await request.form()
    name = (form.get("name") or r.name).strip()[:60]
    rating = int(form.get("rating") or 5)
    rating = max(1, min(5, rating))
    text = (form.get("text") or "").strip()

    if len(text) < 5:
        return RedirectResponse(f"/review/{token}", status_code=303)

    existing = r.review
    if existing:
        existing.name = name
        existing.rating = rating
        existing.text = text
    else:
        review = Review(
            request_id=r.id, name=name,
            rating=rating, text=text, approved=True,
        )
        db.add(review)
    db.commit()

    return RedirectResponse(f"/review/{token}?saved=1", status_code=303)


# ---------- Авторизация ----------

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse("login.html", {
        "request": request, "error": None
    })


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    if username == ADMIN_USER and password == ADMIN_PASSWORD:
        resp = RedirectResponse("/admin", status_code=303)
        resp.set_cookie("admin", "1", httponly=True, max_age=60 * 60 * 24 * 7)
        return resp
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "error": "Неверный логин или пароль"},
        status_code=401,
    )


@app.get("/logout")
def logout():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie("admin")
    return resp


# ---------- Админка ----------

@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, tab: str = "active", db: Session = Depends(get_db)):
    check_admin(request)

    # Все заявки, кроме виртуальных (отзывов с главной)
    all_items = (db.query(ReqModel)
                   .filter(ReqModel.description != VIRTUAL_DESC)
                   .order_by(ReqModel.created_at.desc()).all())

    stats = {
        "total": len(all_items),
        "new": sum(1 for i in all_items if i.status == "new"),
        "in_progress": sum(1 for i in all_items if i.status == "in_progress"),
        "done": sum(1 for i in all_items if i.status == "done"),
    }

    if tab == "new":
        items = [i for i in all_items if i.status == "new"]
    elif tab == "in_progress":
        items = [i for i in all_items if i.status == "in_progress"]
    elif tab == "done":
        items = [i for i in all_items if i.status == "done"]
    elif tab == "all":
        items = all_items
    else:
        items = [i for i in all_items if i.status in ("new", "in_progress")]
        tab = "active"

    return templates.TemplateResponse("admin.html", {
        "request": request,
        "items": items,
        "stats": stats,
        "tab": tab,
    })


@app.get("/admin/edit/{req_id}", response_class=HTMLResponse)
def edit_request(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if not r:
        return RedirectResponse("/admin", status_code=303)
    return templates.TemplateResponse("admin_edit.html", {
        "request": request, "r": r
    })


@app.post("/admin/edit/{req_id}")
async def save_edit(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if not r:
        return RedirectResponse("/admin", status_code=303)

    form = await request.form()
    r.name = (form.get("name") or r.name).strip()
    r.phone = (form.get("phone") or r.phone).strip()
    r.machine = (form.get("machine") or r.machine).strip()
    r.address = (form.get("address") or r.address).strip()
    r.description = (form.get("description") or r.description).strip()
    db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/start/{req_id}")
def start_work(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if r:
        r.status = "in_progress"
        db.commit()
    return RedirectResponse(request.headers.get("referer", "/admin"), status_code=303)


@app.post("/admin/done/{req_id}")
def mark_done(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if r:
        r.status = "done"
        db.commit()
    return RedirectResponse(request.headers.get("referer", "/admin"), status_code=303)


@app.post("/admin/back/{req_id}")
def back_to_new(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if r:
        r.status = "new"
        db.commit()
    return RedirectResponse(request.headers.get("referer", "/admin"), status_code=303)


@app.post("/admin/delete/{req_id}")
def delete_req(req_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    r = db.query(ReqModel).get(req_id)
    if r:
        for a in r.attachments:
            try:
                os.remove(f"uploads/{a.filename}")
            except FileNotFoundError:
                pass
        db.delete(r)
        db.commit()
    return RedirectResponse(request.headers.get("referer", "/admin"), status_code=303)


# ---------- Модерация отзывов в админке ----------

@app.get("/admin/reviews", response_class=HTMLResponse)
def admin_reviews(request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    reviews = db.query(Review).order_by(Review.created_at.desc()).all()
    return templates.TemplateResponse("admin_reviews.html", {
        "request": request, "reviews": reviews
    })


@app.post("/admin/reviews/toggle/{review_id}")
def toggle_review(review_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    rv = db.query(Review).get(review_id)
    if rv:
        rv.approved = not rv.approved
        db.commit()
    return RedirectResponse("/admin/reviews", status_code=303)


@app.post("/admin/reviews/delete/{review_id}")
def delete_review(review_id: int, request: Request, db: Session = Depends(get_db)):
    check_admin(request)
    rv = db.query(Review).get(review_id)
    if rv:
        # Удаляем и виртуальную заявку, если она есть
        if rv.request and rv.request.description == VIRTUAL_DESC:
            db.delete(rv.request)
        db.delete(rv)
        db.commit()
    return RedirectResponse("/admin/reviews", status_code=303)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)