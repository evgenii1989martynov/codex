import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

MSK = timezone(timedelta(hours=3))
DAY = date.fromisoformat(os.environ["REPORT_DATE"]) if os.environ.get("REPORT_DATE") else datetime.now(MSK).date() - timedelta(days=1)
START = datetime.combine(DAY, datetime.min.time(), MSK)
END = START + timedelta(days=1)
ACCOUNTS = (("STARTSEVA", "ИП Старцева"), ("MARTYNOV", "ИП Мартынов"))
OUTPUT = Path(f"WB_Feedback_{DAY.isoformat()}.pdf")


def fetch_json(url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(4):
        try:
            with urlopen(Request(url, data=data, headers=headers), timeout=35) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise RuntimeError(f"HTTP {exc.code}") from None
            delay = 3 * (2 ** attempt)
            for header in ("X-Ratelimit-Retry", "Retry-After"):
                seconds = exc.headers.get(header, "").strip()
                if seconds.isdecimal():
                    delay = max(delay, int(seconds))
            if delay > 180:
                raise RuntimeError(f"HTTP {exc.code}, повтор через {delay} с") from None
            print(f"HTTP {exc.code}, повтор {attempt + 2}/4 через {delay} с", flush=True)
            time.sleep(delay)
        except (URLError, TimeoutError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            errno = getattr(reason, "errno", None)
            detail = type(reason).__name__
            if errno is not None:
                detail += f" (errno {errno})"
            if attempt == 3:
                raise RuntimeError(detail) from None
            print(f"{detail}, повтор {attempt + 2}/4", flush=True)
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("Сервис недоступен")


def collect_kind(token, kind):
    rows, seen = [], set()
    for answered in (True, False):
        skip = 0
        while True:
            query = urlencode({
                "isAnswered": str(answered).lower(), "take": 5000, "skip": skip,
                "dateFrom": int(START.timestamp()), "dateTo": int(END.timestamp()) - 1,
                "order": "dateDesc",
            })
            data = fetch_json(
                f"https://feedbacks-api.wildberries.ru/api/v1/{kind}?{query}",
                {"Authorization": token},
            )["data"]
            page = data.get(kind) or []
            for item in page:
                identifier = item.get("id")
                if not identifier or identifier in seen:
                    continue
                seen.add(identifier)
                try:
                    stamp = datetime.fromisoformat(item["createdDate"].replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    stamp = stamp.astimezone(MSK)
                except (KeyError, ValueError, TypeError):
                    continue
                if not START <= stamp < END:
                    continue
                detail = item.get("productDetails") or {}
                rows.append({
                    "time": stamp.strftime("%H:%M"), "stamp": stamp.timestamp(),
                    "product": detail.get("productName") or "Название не получено",
                    "article": detail.get("supplierArticle") or "Артикул не получен",
                    "rating": item.get("productValuation"),
                    "answered": answered, "text": item.get("text") or "",
                    "pros": item.get("pros") or "", "cons": item.get("cons") or "",
                })
            time.sleep(.45)
            if len(page) < 5000:
                break
            skip += len(page)
            if skip >= 200000:
                raise RuntimeError("Предел пагинации")
    return sorted(rows, key=lambda row: row["stamp"], reverse=True)


def collect():
    accounts = []
    for key, name in ACCOUNTS:
        token = os.environ.get(f"WB_{key}_TOKEN", "").strip()
        if not token:
            raise RuntimeError("Не настроен доступ к WB")
        account = {"name": name, "feedbacks": [], "questions": [], "errors": []}
        for kind, label in (("feedbacks", "Отзывы"), ("questions", "Вопросы")):
            try:
                account[kind] = collect_kind(token, kind)
            except (RuntimeError, KeyError, TypeError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                print(f"{name}, {label}: {reason}", flush=True)
                account["errors"].append(f"{label} за {DAY:%d.%m.%Y} получены не полностью")
        accounts.append(account)
    return accounts


def collect_report():
    accounts = collect()
    if all(len(account["errors"]) == 2 for account in accounts):
        print("Оба кабинета временно без данных. Повтор сбора через 120 с.", flush=True)
        time.sleep(120)
        accounts = collect()
        if all(len(account["errors"]) == 2 for account in accounts):
            raise RuntimeError("Не удалось получить данные обоих кабинетов после повторного сбора")
    return accounts


def clean(value):
    text = str(value or "")
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[скрыто]", text)
    text = re.sub(r"(?<!\d)(?:\+7|8)[\s()\-]*\d{3}[\s()\-]*\d{3}[\s()\-]*\d{2}[\s()\-]*\d{2}(?!\d)", "[скрыто]", text)
    # Keep characters supported by the embedded font.
    glyphs = pdfmetrics.getFont("Body").face.charToGlyph
    return escape("".join(c if ord(c) in glyphs or c in "\n\t" else "" for c in text)).replace("\n", "<br/>")


def drafts(text):
    if re.search(r"размер|маломер|большемер|не подош", text, re.I):
        return [
            "Спасибо за отзыв. Нам жаль, что размер не подошёл. Подскажите, какой размер вы выбрали и что оказалось неудобным.",
            "Благодарим за замечание о размере. Уточните, пожалуйста, какие параметры отличались от ожидаемых.",
            "Спасибо, что сообщили. Напишите нам в чат продавца, чтобы мы помогли разобраться с размером.",
        ]
    if re.search(r"слом|брак|разбит|порван|трещ|не работает|дефект", text, re.I):
        return [
            "Спасибо за отзыв. Нам жаль, что товар пришёл с дефектом. Уточните, пожалуйста, что именно было повреждено.",
            "Благодарим за информацию. Расскажите, пожалуйста, в каком состоянии товар был при получении.",
            "Спасибо, что сообщили о проблеме. Напишите нам в чат продавца, чтобы мы могли разобраться.",
        ]
    return [
        "Спасибо за отзыв. Нам жаль, что товар вас разочаровал. Расскажите, пожалуйста, что пошло не так.",
        "Благодарим за обратную связь. Уточните, пожалуйста, какие особенности товара вызвали вопросы.",
        "Спасибо, что сообщили о проблеме. Напишите нам в чат продавца, чтобы мы могли разобраться.",
    ]


def render(accounts):
    font_dir = Path("/usr/share/fonts/truetype/dejavu")
    pdfmetrics.registerFont(TTFont("Body", str(font_dir / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont("Bold", str(font_dir / "DejaVuSans-Bold.ttf")))
    ink, muted = colors.HexColor("#17243b"), colors.HexColor("#586783")
    purple, light = colors.HexColor("#7437a8"), colors.HexColor("#f5effa")
    red, pink = colors.HexColor("#b42318"), colors.HexColor("#fff0ee")
    styles = {
        "body": ParagraphStyle("body", fontName="Body", fontSize=8, leading=11, textColor=ink),
        "small": ParagraphStyle("small", fontName="Body", fontSize=7, leading=10, textColor=muted),
        "title": ParagraphStyle("title", fontName="Bold", fontSize=23, leading=29, textColor=ink),
        "head": ParagraphStyle("head", fontName="Bold", fontSize=15, leading=20, textColor=ink),
        "label": ParagraphStyle("label", fontName="Bold", fontSize=9, leading=12, textColor=purple),
        "alert": ParagraphStyle("alert", fontName="Bold", fontSize=10, leading=14, textColor=red),
        "metric": ParagraphStyle("metric", fontName="Bold", fontSize=15, leading=20, textColor=purple, alignment=TA_CENTER),
    }

    def p(value, style="body"):
        return Paragraph(clean(value), styles[style])

    def rich(value, style="body"):
        return Paragraph(value, styles[style])

    doc = SimpleDocTemplate(str(OUTPUT), pagesize=A4, leftMargin=15*mm, rightMargin=15*mm,
                            topMargin=15*mm, bottomMargin=16*mm,
                            title=f"Wildberries · Отзывы и вопросы · {DAY}")
    width = A4[0] - 30*mm
    reviews = [r for a in accounts for r in a["feedbacks"]]
    questions = [r for a in accounts for r in a["questions"]]
    low = [r for r in reviews if r["rating"] in (1, 2, 3)]
    review_ok = all("Отзывы" not in " ".join(a["errors"]) for a in accounts)
    question_ok = all("Вопросы" not in " ".join(a["errors"]) for a in accounts)
    story = [p("СВОДКА ПО ОБРАТНОЙ СВЯЗИ · WILDBERRIES", "label"),
             p("Отзывы и вопросы", "title"), p(f"За {DAY:%d.%m.%Y} · два кабинета", "small"), Spacer(1, 6*mm)]
    metrics = [[p(str(len(reviews)) if review_ok else "н/д", "metric"),
                p(str(len(low)) if review_ok else "н/д", "metric"),
                p(str(len(questions)) if question_ok else "н/д", "metric")],
               [p("отзывов", "small"), p("отзывов на 1–3★", "small"), p("вопросов за день", "small")]]
    metric_table = Table(metrics, colWidths=[width/3]*3)
    metric_table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), light), ("BOX", (0,0), (-1,-1), .6, colors.HexColor("#e6dcef")),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LEFTPADDING", (0,0), (-1,-1), 10),
        ("BOTTOMPADDING", (0,-1), (-1,-1), 9),
    ]))
    story.append(metric_table)
    if low:
        story += [Spacer(1, 4*mm), p(f"Внимание · найдено отзывов на 1–3★ · {len(low)}. Строки выделены красным.", "alert")]
    for index, account in enumerate(accounts):
        story.append(PageBreak() if index else Spacer(1, 5*mm))
        story += [p(account["name"], "head")]
        ratings = [r["rating"] for r in account["feedbacks"] if r["rating"] in (1,2,3,4,5)]
        if ratings:
            story.append(p(f"{len(account['feedbacks'])} отзывов · {sum(ratings)/len(ratings):.1f}★ средняя оценка", "small"))
        for error in account["errors"]:
            story.append(p(error, "alert"))
        if not account["questions"] and not any("Вопросы" in e for e in account["errors"]):
            story.append(p("Вопросов за день не найдено.", "small"))
        story.append(Spacer(1, 3*mm))
        rows = account["feedbacks"]
        if rows:
            data = [[p(v, "label") for v in ("Время", "Товар", "Оценка", "Артикул", "Текст отзыва")]]
            low_indexes = []
            for row in rows:
                rating = row["rating"]
                stars = ("★"*rating + "☆"*(5-rating)) if rating in (1,2,3,4,5) else "н/д"
                if rating in (1,2,3):
                    low_indexes.append(len(data))
                    rating_text = rich(clean(stars) + f"<br/><font color='#b42318'><b>Внимание · {rating}★</b></font>", "body")
                else:
                    rating_text = p(stars)
                text = [row["text"]] if row["text"] else []
                if row["pros"]: text.append("Плюсы · " + row["pros"])
                if row["cons"]: text.append("Минусы · " + row["cons"])
                data.append([p(row["time"]), p(row["product"]), rating_text, p(row["article"]),
                             p("\n".join(text) if text else "Без текста", "body" if text else "small")])
            table = LongTable(data, colWidths=[width*x for x in (.09,.28,.15,.17,.31)], repeatRows=1, splitInRow=1)
            commands = [
                ("BACKGROUND",(0,0),(-1,0),light), ("VALIGN",(0,0),(-1,-1),"TOP"),
                ("LINEBELOW",(0,0),(-1,0),.7,colors.HexColor("#e6dcef")),
                ("LINEBELOW",(0,1),(-1,-1),.35,colors.HexColor("#e8eef5")),
                ("LEFTPADDING",(0,0),(-1,-1),5), ("RIGHTPADDING",(0,0),(-1,-1),5),
                ("TOPPADDING",(0,0),(-1,-1),6), ("BOTTOMPADDING",(0,0),(-1,-1),6),
            ]
            for n in low_indexes:
                commands += [("BACKGROUND",(0,n),(-1,n),pink), ("LINEBEFORE",(0,n),(0,n),2,red)]
            table.setStyle(TableStyle(commands))
            story.append(table)
            for row in rows:
                if row["rating"] in (1,2,3):
                    story += [Spacer(1, 3*mm), p(f"Варианты ответа · {row['product']} · {row['article']}", "alert")]
                    for n, draft in enumerate(drafts(" ".join((row["text"], row["pros"], row["cons"]))), 1):
                        story.append(p(f"{n}. {draft}"))
        elif not any("Отзывы" in e for e in account["errors"]):
            story.append(p("Отзывов за день не найдено.", "small"))
        if account["questions"]:
            story += [Spacer(1, 4*mm), p("Вопросы покупателей", "label")]
            data = [[p(v, "label") for v in ("Время", "Товар", "Артикул", "Статус", "Вопрос")]]
            for row in account["questions"]:
                data.append([p(row["time"]), p(row["product"]), p(row["article"]),
                             p("Ответ дан" if row["answered"] else "Без ответа"), p(row["text"])])
            table = LongTable(data, colWidths=[width*x for x in (.09,.25,.16,.15,.35)], repeatRows=1, splitInRow=1)
            table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),light), ("VALIGN",(0,0),(-1,-1),"TOP"),
                                       ("LINEBELOW",(0,0),(-1,-1),.4,colors.HexColor("#e8eef5"))]))
            story.append(table)
    story += [Spacer(1, 5*mm), p("Источник · WB API. Время московское. Артикул продавца из поля supplierArticle.", "small")]

    def footer(canvas, _doc):
        canvas.setFont("Body", 7)
        canvas.setFillColor(muted)
        canvas.drawRightString(A4[0]-15*mm, 9*mm, str(_doc.page))

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    if not OUTPUT.read_bytes().startswith(b"%PDF-"):
        raise RuntimeError("PDF не создан")


def telegram_config():
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    targets = [os.environ["TELEGRAM_CHAT_ID"].strip(), os.environ["TELEGRAM_REPORT_GROUP_ID"].strip()]
    if not re.fullmatch(r"\d+", targets[0]) or not re.fullmatch(r"-\d+", targets[1]):
        raise RuntimeError("Неверные адреса Telegram")
    base = "https://api.telegram.org/bot" + token
    for target in targets:
        chat = fetch_json(base + "/getChat", {"Content-Type": "application/json"}, {"chat_id": target})
        if not chat.get("ok") or str(chat["result"]["id"]) != target:
            raise RuntimeError("Адрес Telegram не подтверждён")
        if target.startswith("-") and "итоги" not in chat["result"].get("title", "").casefold():
            raise RuntimeError("Группа Telegram не подтверждена")
    return base, targets


def deliver():
    base, targets = telegram_config()
    boundary = "----WBFeedback" + os.urandom(16).hex()
    caption = f"📋 Wildberries | Отзывы и вопросы за {DAY:%d.%m.%Y}\nКабинеты ИП Старцева и ИП Мартынов. Подробный отчёт в PDF."
    for target in targets:
        parts = []
        for name, value in (("chat_id", target), ("caption", caption)):
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{OUTPUT.name}\"\r\nContent-Type: application/pdf\r\n\r\n".encode())
        parts.append(OUTPUT.read_bytes())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        try:
            with urlopen(Request(base + "/sendDocument", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}), timeout=90) as response:
                result = json.load(response)
            message = result.get("result", {})
            document = message.get("document", {})
            if not result.get("ok") or document.get("file_name") != OUTPUT.name or document.get("mime_type") != "application/pdf":
                raise RuntimeError("Тип PDF не подтверждён")
            if str(message.get("chat", {}).get("id")) != target or not message.get("message_id"):
                raise RuntimeError("Получатель PDF не подтверждён")
            recipient = "группа" if target.startswith("-") else "личный чат"
            print(f"{OUTPUT.name}: {recipient}, message_id={message['message_id']}", flush=True)
        except (HTTPError, URLError, TimeoutError, ValueError):
            raise RuntimeError("Доставка Telegram не подтверждена") from None


if __name__ == "__main__":
    try:
        accounts = collect_report()
        sending = os.environ.get("SEND_WB_FEEDBACK") == "true"
        if not sending and any(account["errors"] for account in accounts):
            raise RuntimeError("Проверка доступа к обоим кабинетам WB не пройдена полностью")
        render(accounts)
        if sending:
            deliver()
        else:
            telegram_config()
        print("Отчёт WB подготовлен" + (" и доставлен" if sending else " по обоим кабинетам"))
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit("Не удалось подготовить или доставить отчёт WB") from None
