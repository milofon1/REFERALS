import asyncio, hashlib, html, json, logging, os, re, time
from contextvars import ContextVar
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import asyncpg
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.dispatcher.flags import get_flag
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import BaseStorage
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton as B,
                           InlineKeyboardMarkup as KB, InputMediaPhoto, Message)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

# ---------- CONFIG ----------
TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x]
BASE_URL = (os.getenv("BASE_URL") or os.getenv("RENDER_EXTERNAL_URL", "")).rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
INSTANCE = os.urandom(6).hex()  # tells two Render instances apart during a deploy
SUP_LIMIT, SUP_WINDOW_MIN = 5, 10  # support: at most 5 user messages per 10 minutes


def clean_dsn(url):
    p = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(p.query) if k != "channel_binding"]
    return urlunparse(p._replace(query=urlencode(q)))


DSN = clean_dsn(os.environ["DATABASE_URL"])
db: asyncpg.Pool = None
esc = html.escape
COIN = "🪙"


def statement_cache_size(dsn):
    endpoint = urlparse(dsn)
    if (endpoint.hostname or "").endswith(".pooler.supabase.com") and endpoint.port == 5432:
        return 100  # Supabase session mode supports prepared statements.
    return 0

# ---------- TEXTS (ru, uk, en) ----------
LANGS = ("ru", "uk", "en")
T = {
    "choose": ("Выберите язык / Оберіть мову / Choose language",) * 3,
    "welcome": ("Привет! Здесь можно найти людей для взаимных рефералов.\n\nВыполняйте чужие задания, получайте монеты 🪙 и платите ими тем, кто выполнит ваши.",
                "Привіт! Тут можна знайти людей для взаємних рефералів.\n\nВиконуйте чужі завдання, отримуйте монети 🪙 і платіть ними тим, хто виконає ваші.",
                "Hi! Find people for mutual referrals here.\n\nComplete other people's tasks, earn coins 🪙 and pay them to those who complete yours."),
    "menu": ("Меню · 🪙 свободно: <b>{f}</b>", "Меню · 🪙 вільно: <b>{f}</b>", "Menu · 🪙 available: <b>{f}</b>"),
    "b_new": ("➕ Новая анкета", "➕ Нова анкета", "➕ New listing"),
    "b_cat": ("🔎 Каталог", "🔎 Каталог", "🔎 Catalog"),
    "b_my": ("📋 Мои анкеты", "📋 Мої анкети", "📋 My listings"),
    "b_lang": ("🌐 Язык", "🌐 Мова", "🌐 Language"),
    "b_coins": ("🪙 Монеты", "🪙 Монети", "🪙 Coins"),
    "b_notif": ("🔔 Уведомления", "🔔 Сповіщення", "🔔 Notifications"),
    "b_invite": ("🤝 Пригласить друга", "🤝 Запросити друга", "🤝 Invite a friend"),
    "c_all": ("Все", "Усі", "All"),
    "c_bot": ("🤖 Бот", "🤖 Бот", "🤖 Bot"),
    "c_channel": ("📢 Канал", "📢 Канал", "📢 Channel"),
    "c_other": ("📦 Другое", "📦 Інше", "📦 Other"),
    "q_cat": ("Выберите категорию:", "Оберіть категорію:", "Choose a category:"),
    "q_title": ("Шаг 2 из 4. Название сервиса, например MyBot (до 60 символов):",
                "Крок 2 з 4. Назва сервісу, наприклад MyBot (до 60 символів):",
                "Step 2 of 4. Service name, e.g. MyBot (up to 60 chars):"),
    "q_desc": ("Шаг 3 из 4. Описание (необязательно): что нужно сделать, например «подпишись на спонсоров, потом запусти фрикейс». До 300 символов.",
               "Крок 3 з 4. Опис (необов'язково): що треба зробити, наприклад «підпишись на спонсорів, потім запусти фрікейс». До 300 символів.",
               "Step 3 of 4. Description (optional): what to do, e.g. “subscribe to the sponsors, then spin the free case”. Up to 300 chars."),
    "q_link": ("Шаг 4 из 4. Реферальная ссылка. Подойдут: t.me/MyBot, https://..., @MyBot, tg://resolve?domain=MyBot",
               "Крок 4 з 4. Реферальне посилання. Підійдуть: t.me/MyBot, https://..., @MyBot, tg://resolve?domain=MyBot",
               "Step 4 of 4. Referral link. Accepted: t.me/MyBot, https://..., @MyBot, tg://resolve?domain=MyBot"),
    "bad": ("Не распознал ссылку. Примеры: t.me/MyBot, https://site.com/?ref=1, @MyBot, tg://resolve?domain=MyBot",
            "Не розпізнав посилання. Приклади: t.me/MyBot, https://site.com/?ref=1, @MyBot, tg://resolve?domain=MyBot",
            "Could not read the link. Examples: t.me/MyBot, https://site.com/?ref=1, @MyBot, tg://resolve?domain=MyBot"),
    "saved": ("✅ Анкета опубликована!\n\nЗа каждое выполненное задание вы платите {p} 🪙. Цену можно изменить в «Мои анкеты».",
              "✅ Анкету опубліковано!\n\nЗа кожне виконане завдання ви платите {p} 🪙. Ціну можна змінити в «Мої анкети».",
              "✅ Listing published!\n\nYou pay {p} 🪙 for each completed task. Change the price in “My listings”."),
    "empty": ("Пока ничего нет.", "Поки нічого немає.", "Nothing here yet."),
    "write": ("✉️ Написать", "✉️ Написати", "✉️ Message"),
    "report": ("⚠️ Пожаловаться", "⚠️ Поскаржитись", "⚠️ Report"),
    "thanks": ("Жалоба отправлена", "Скаргу надіслано", "Report sent"),
    "renew": ("🔄 Продлить", "🔄 Продовжити", "🔄 Renew"),
    "delete": ("🗑 Удалить", "🗑 Видалити", "🗑 Delete"),
    "done": ("Готово", "Готово", "Done"),
    "yours": ("Это ваша анкета", "Це ваша анкета", "This is your listing"),
    "hidden": ("(скрыта)", "(прихована)", "(hidden)"),
    "paused_tag": ("⏸ на паузе: нужно {p} 🪙 свободных", "⏸ на паузі: потрібно {p} 🪙 вільних", "⏸ paused: needs {p} 🪙 available"),
    "boosted_tag": ("🚀 в топе до {d}", "🚀 у топі до {d}", "🚀 on top until {d}"),
    "expiring": ("Анкета «{t}» скоро исчезнет. Продлить?", "Анкета «{t}» скоро зникне. Продовжити?",
                 "Listing “{t}” will expire soon. Renew?"),
    "sub": ("Чтобы смотреть следующие анкеты, подпишитесь на канал {ch}",
            "Щоб переглядати наступні анкети, підпішіться на канал {ch}",
            "To see more listings, subscribe to the channel: {ch}"),
    "b_sub": ("📢 Подписаться", "📢 Підписатися", "📢 Subscribe"),
    "b_admin": ("🛠 Адмін-панель", "🛠 Адмін-панель", "🛠 Адмін-панель"),
    "claim_before_ask": ("Шаг 1 из 2. Пришлите скриншот ДО запуска: на нём должно быть видно, что вы ещё не запускали бота и не регистрировались. Без него заявка не создаётся.",
                         "Крок 1 з 2. Надішліть скриншот ДО запуску: на ньому має бути видно, що ви ще не запускали бота і не реєструвалися. Без нього заявка не створюється.",
                         "Step 1 of 2. Send a screenshot BEFORE you start: it must show you have not started the bot or signed up yet. Without it the claim is not created."),
    "claim_after_ask": ("Шаг 2 из 2. Пришлите скриншот ПОСЛЕ выполнения: регистрация или результат.",
                        "Крок 2 з 2. Надішліть скриншот ПІСЛЯ виконання: реєстрація або результат.",
                        "Step 2 of 2. Send a screenshot AFTER completing: the sign-up or the result."),
    "reason_ask": ("Укажите причину отказа одним сообщением: что именно не выполнено. Без причины отказ не отправится.\n\nПередумали — нажмите «Отменить»: заявка останется на проверке, кнопки под ней сохранятся.",
                   "Вкажіть причину відмови одним повідомленням: що саме не виконано. Без причини відмова не надішлеться.\n\nПередумали — натисніть «Відмінити»: заявка залишиться на перевірці, кнопки під нею збережуться.",
                   "Give the reason for declining in one message: what was not done. Without a reason the decline is not sent.\n\nChanged your mind? Tap “Cancel”: the claim stays open and its buttons remain."),
    "b_pm": ("🖼 Скринов: {n}", "🖼 Скрінів: {n}", "🖼 Screenshots: {n}"),
    "pm_set": ("Теперь нужно скриншотов: {n}", "Тепер потрібно скрінів: {n}", "Now screenshots required: {n}"),
    "b_price": ("💰 Оплата: {n} 🪙", "💰 Оплата: {n} 🪙", "💰 Pay: {n} 🪙"),
    "price_set": ("Теперь за задание вы платите {n} 🪙. Дороже — заметнее в каталоге, но монеты тратятся быстрее.",
                  "Тепер за завдання ви платите {n} 🪙. Дорожче — помітніше в каталозі, але монети витрачаються швидше.",
                  "You now pay {n} 🪙 per task. Higher pay stands out in the catalog, but coins run out faster."),
    "b_boost": ("🚀 Поднять в топ · {n} 🪙", "🚀 Підняти в топ · {n} 🪙", "🚀 Boost to top · {n} 🪙"),
    "boost_ok": ("🚀 Анкета поднята в топ каталога на {h} ч. Списано {n} 🪙.",
                 "🚀 Анкету піднято в топ каталогу на {h} год. Списано {n} 🪙.",
                 "🚀 Listing boosted to the top for {h} h. {n} 🪙 spent."),
    "boost_no": ("Не хватает свободных монет: нужно {n} 🪙, у вас {f}.", "Не вистачає вільних монет: потрібно {n} 🪙, у вас {f}.",
                 "Not enough available coins: {n} 🪙 needed, you have {f}."),
    "boost_off": ("Подъём анкет сейчас отключён.", "Підняття анкет зараз вимкнено.", "Boosting is turned off right now."),
    "sup_done": ("✅ Вопрос решён", "✅ Питання вирішено", "✅ Issue solved"),
    "sup_closed": ("Спасибо! Вопрос закрыт. Если понадобится, напишите в поддержку.",
                   "Дякуємо! Питання закрито. Якщо знову буде потрібно, напишіть у підтримку.",
                   "Thanks! The issue is closed. If you need more help, contact support again."),
    "sup_got": ("✅ Отправлено. Ответ придёт сюда, в этот чат.", "✅ Надіслано. Відповідь прийде сюди, у цей чат.",
                "✅ Sent. The reply will come here, in this chat."),
    "sup_admin_closed": ("✅ Администратор закрыл вопрос. Если нужно, напишите снова.",
                         "✅ Адміністратор закрив питання. Якщо потрібно, напишіть знову.",
                         "✅ An admin closed the issue. Write again if needed."),
    "b_tasks": ("📋 Мои задания", "📋 Мої завдання", "📋 My tasks"),
    "tasks_head": ("📋 <b>Мои задания</b>\n\nОткройте заявку, чтобы узнать её статус и сроки.",
                   "📋 <b>Мої завдання</b>\n\nВідкрийте заявку, щоб побачити її статус і строки.",
                   "📋 <b>My tasks</b>\n\nOpen a claim to see its status and deadlines."),
    "tk_pending": ("⏳ На просмотре у заказчика", "⏳ На перегляді у замовника", "⏳ Waiting for the author"),
    "tk_done": ("✅ Выполнено", "✅ Виконано", "✅ Done"),
    "tk_rejected": ("❌ Не засчитано", "❌ Не зараховано", "❌ Not counted"),
    "tk_empty": ("—", "—", "—"),
    "b_cancel": ("❌ Отменить", "❌ Відмінити", "❌ Cancel"),
    "open_link": ("🔗 Открыть ссылку", "🔗 Відкрити посилання", "🔗 Open link"),
    "b_skip": ("⏭ Пропустить", "⏭ Пропустити", "⏭ Skip"),
    "need_text": ("Нужен текст. Напишите сообщением или нажмите «Отменить».", "Потрібен текст. Напишіть повідомленням або натисніть «Відмінити».",
                  "Text is needed. Write a message or tap “Cancel”."),
    "b_rating": ("👤 Профиль", "👤 Профіль", "👤 Profile"),
    "b_rules": ("⚖️ Правила", "⚖️ Правила", "⚖️ Rules"),
    "b_back": ("◀️ Назад", "◀️ Назад", "◀️ Back"),
    "b_what": ("❓ Как это работает", "❓ Як це працює", "❓ How it works"),
    "b_top": ("🥇 Топ", "🥇 Топ", "🥇 Top"),
    "b_accept": ("✅ Согласен", "✅ Погоджуюсь", "✅ I agree"),
    "claim": ("▶️ Выполнить · +{n} 🪙", "▶️ Виконати · +{n} 🪙", "▶️ Complete · +{n} 🪙"),
    "yes_btn": ("✅ Подтвердить", "✅ Підтвердити", "✅ Confirm"),
    "no_btn": ("❌ Не было", "❌ Не було", "❌ Not done"),
    "claim_ask": ("Пришлите скриншот регистрации по этой ссылке (фото). Без доказательства заявка не создаётся.",
                  "Надішліть скриншот реєстрації за цим посиланням (фото). Без доказу заявка не створюється.",
                  "Send a screenshot of your sign-up through this link (photo). Without proof the claim is not created."),
    "claim_need_photo": ("Нужен скриншот. Пришлите фото или /cancel.", "Потрібен скриншот. Надішліть фото або /cancel.",
                         "A screenshot is needed. Send a photo or /cancel."),
    "claim_sent": ("✅ Заявка отправлена автору. Для вас зарезервировано {p} 🪙. Если автор не ответит за {d} ч., задание засчитается автоматически.",
                   "✅ Заявку надіслано автору. Для вас зарезервовано {p} 🪙. Якщо автор не відповість за {d} год., завдання зарахується автоматично.",
                   "✅ Claim sent to the author. {p} 🪙 are reserved for you. If there is no answer in {d} hours, it counts automatically."),
    "claim_author": ("🔔 {who} утверждает, что выполнил задание на вашу анкету «{t}». Скриншот(ы) выше.\n\n🔒 Оплата {p} 🪙 зарезервирована. Проверьте и подтвердите. Без ответа за {d} ч. засчитаем автоматически.",
                     "🔔 {who} стверджує, що виконав завдання на вашу анкету «{t}». Скриншот(и) вище.\n\n🔒 Оплату {p} 🪙 зарезервовано. Перевірте і підтвердіть. Без відповіді за {d} год. зарахуємо автоматично.",
                     "🔔 {who} says they completed the task on your listing “{t}”. Screenshot(s) above.\n\n🔒 Payment of {p} 🪙 is reserved. Check and confirm. No answer in {d} hours and it counts automatically."),
    "claim_ok": ("✅ Задание по «{t}» засчитано: +{n} 🪙. Свободно: {f} 🪙.",
                 "✅ Завдання по «{t}» зараховано: +{n} 🪙. Вільно: {f} 🪙.",
                 "✅ Task on “{t}” counted: +{n} 🪙. Available: {f} 🪙."),
    "claim_paid": ("💸 −{n} 🪙: {who} выполнил задание по анкете «{t}»{auto}. Свободно: {f} 🪙.",
                   "💸 −{n} 🪙: {who} виконав завдання за анкетою «{t}»{auto}. Вільно: {f} 🪙.",
                   "💸 −{n} 🪙: {who} completed the task on your listing “{t}”{auto}. Available: {f} 🪙."),
    "auto_note": (" (засчитано автоматически)", " (зараховано автоматично)", " (counted automatically)"),
    "claim_fake": ("⚠️ Заявка по «{t}» признана фейком. Штраф −{n} 🪙.", "⚠️ Заявку по «{t}» визнано фейком. Штраф −{n} 🪙.",
                   "⚠️ The claim on “{t}” was ruled fake. Penalty −{n} 🪙."),
    "claim_refund": ("↩️ Заявка на «{t}» признана фейком. Резерв {n} 🪙 вернулся вам.",
                     "↩️ Заявку на «{t}» визнано фейком. Резерв {n} 🪙 повернувся вам.",
                     "↩️ The claim on “{t}” was ruled fake. The {n} 🪙 reserve is back to you."),
    "claim_expired": ("⌛ Спор по «{t}» закрыт без решения. Монеты никому не начислены, резерв вернулся автору.",
                      "⌛ Спір щодо «{t}» закрито без рішення. Монети нікому не нараховано, резерв повернувся автору.",
                      "⌛ The dispute on “{t}” closed without a decision. No coins moved, the reserve went back to the author."),
    "claim_disputed": ("⚖️ Автор возразил: «{r}». Спор рассмотрит администратор, мы сообщим результат.",
                       "⚖️ Автор заперечив: «{r}». Спір розгляне адміністратор, ми повідомимо результат.",
                       "⚖️ The author disputed it: “{r}”. An admin will review it and we will let you know."),
    "dispute_sent": ("Спор открыт. Администратор посмотрит доказательство. Резерв останется до решения.",
                     "Спір відкрито. Адміністратор перегляне доказ. Резерв залишиться до рішення.",
                     "Dispute opened. An admin will review the proof. The reserve stays until the decision."),
    "b_support": ("🆘 Поддержка", "🆘 Підтримка", "🆘 Support"),
    "skip": ("⏭ Уже зарегистрирован", "⏭ Вже зареєстрований", "⏭ Already registered"),
    "sup_ask": ("Опишите вопрос или предложение одним сообщением (текст или фото). /cancel — отмена.",
                "Опишіть питання або пропозицію одним повідомленням (текст або фото). /cancel — скасувати.",
                "Describe your question or suggestion in one message (text or photo). /cancel to stop."),
    "sup_reply": ("💬 <b>Ответ поддержки</b>\n\n{text}", "💬 <b>Відповідь підтримки</b>\n\n{text}",
                  "💬 <b>Support reply</b>\n\n{text}"),
    "adm_msg": ("💬 <b>Сообщение от администрации</b>\n\n{text}", "💬 <b>Повідомлення від адміністрації</b>\n\n{text}",
                "💬 <b>Message from the admins</b>\n\n{text}"),
    "adm_msg_media": ("💬 <b>Сообщение от администрации</b> ⬇️", "💬 <b>Повідомлення від адміністрації</b> ⬇️",
                      "💬 <b>Message from the admins</b> ⬇️"),
    "b_reply": ("✍️ Ответить", "✍️ Відповісти", "✍️ Reply"),
    "n_paused": ("⏸ <b>Ваши анкеты на паузе</b>\n\nСвободных монет: {f} 🪙. Этого не хватает, чтобы оплатить следующее задание, поэтому анкеты скрыты из каталога.\n\nВыполните задание из каталога: после подтверждения анкеты вернутся сами.",
                 "⏸ <b>Ваші анкети на паузі</b>\n\nВільних монет: {f} 🪙. Цього не вистачає, щоб оплатити наступне завдання, тому анкети приховано з каталогу.\n\nВиконайте завдання з каталогу: після підтвердження анкети повернуться самі.",
                 "⏸ <b>Your listings are paused</b>\n\nAvailable coins: {f} 🪙. That is not enough to pay for the next task, so your listings are hidden from the catalog.\n\nComplete a task from the catalog: once it is confirmed, they come back automatically."),
    "n_resumed": ("▶️ Свободных монет снова хватает ({f} 🪙). Ваши анкеты снова в каталоге.",
                  "▶️ Вільних монет знову достатньо ({f} 🪙). Ваші анкети знову в каталозі.",
                  "▶️ You have enough available coins again ({f} 🪙). Your listings are back in the catalog."),
    "n_low": ("🪙 Осталась {f} свободная монета. Когда она уйдёт в резерв, анкеты встанут на паузу.",
              "🪙 Залишилась {f} вільна монета. Коли вона піде в резерв, анкети стануть на паузу.",
              "🪙 {f} available coin left. Once it is reserved, your listings will pause."),
    "n_invite": ("🤝 Ваш друг выполнил задания разных авторов: +{n} 🪙.", "🤝 Ваш друг виконав завдання різних авторів: +{n} 🪙.",
                 "🤝 Your friend completed tasks for different authors: +{n} 🪙."),
    "n_admin_add": ("🎁 Администрация начислила вам +{n} 🪙.{note}\nСвободно: {f} 🪙.",
                    "🎁 Адміністрація нарахувала вам +{n} 🪙.{note}\nВільно: {f} 🪙.",
                    "🎁 The admins added +{n} 🪙 to your account.{note}\nAvailable: {f} 🪙."),
    "n_admin_sub": ("🪙 Администрация списала {n} 🪙.{note}\nСвободно: {f} 🪙.",
                    "🪙 Адміністрація списала {n} 🪙.{note}\nВільно: {f} 🪙.",
                    "🪙 The admins removed {n} 🪙 from your account.{note}\nAvailable: {f} 🪙."),
    "n_note": ("\nПричина: {r}", "\nПричина: {r}", "\nReason: {r}"),
    "n_start": ("🎁 Стартовый бонус: +{n} 🪙.", "🎁 Стартовий бонус: +{n} 🪙.", "🎁 Welcome bonus: +{n} 🪙."),
    "my_title": ("📋 <b>Мои анкеты</b>", "📋 <b>Мої анкети</b>", "📋 <b>My listings</b>"),
    "proof_dup": ("Этот скриншот уже использовали в другой заявке. Сделайте новый скриншот и пришлите его.",
                  "Цей скриншот уже використовували в іншій заявці. Зробіть новий скриншот і надішліть його.",
                  "This screenshot was already used in another claim. Take a new screenshot and send it."),
    "proof_same": ("Скриншоты ДО и ПОСЛЕ одинаковые. Пришлите скриншот ПОСЛЕ выполнения.",
                   "Скриншоти ДО і ПІСЛЯ однакові. Надішліть скриншот ПІСЛЯ виконання.",
                   "The BEFORE and AFTER screenshots are the same. Send the AFTER screenshot."),
    "sup_slow": ("Слишком много сообщений подряд. Подождите несколько минут: администратор уже видит ваш вопрос.",
                 "Забагато повідомлень поспіль. Зачекайте кілька хвилин: адміністратор уже бачить ваше питання.",
                 "Too many messages in a row. Wait a few minutes: an admin already sees your question."),
    "n_digest": ("🆕 За сутки в каталоге появилось новых анкет: <b>{n}</b>. За каждое выполненное задание вы получаете монеты 🪙.",
                 "🆕 За добу в каталозі з'явилося нових анкет: <b>{n}</b>. За кожне виконане завдання ви отримуєте монети 🪙.",
                 "🆕 New listings in the catalog in the last day: <b>{n}</b>. You earn coins 🪙 for each completed task."),
    "remind": ("⏰ Через 2 часа заявка на «{t}» засчитается автоматически и {p} 🪙 уйдут исполнителю. Проверьте её и подтвердите или отклоните.",
               "⏰ Через 2 години заявка на «{t}» зарахується автоматично і {p} 🪙 підуть виконавцю. Перевірте її і підтвердіть або відхиліть.",
               "⏰ In 2 hours the claim on “{t}” counts automatically and {p} 🪙 go to the executor. Check it and confirm or decline."),
    "dispute_limit": ("Лимит споров исчерпан ({n} из последних 10 заявок). Подтвердите заявку или дождитесь автозачёта.",
                      "Ліміт спорів вичерпано ({n} з останніх 10 заявок). Підтвердіть заявку або дочекайтесь автозарахування.",
                      "Dispute limit reached ({n} of the last 10 claims). Confirm the claim or wait for the automatic count."),
    "claim_done": ("Заявка уже рассмотрена.", "Заявку вже розглянуто.", "This claim is already decided."),
    "claim_gone": ("Анкета больше не доступна.", "Анкета більше не доступна.", "This listing is no longer available."),
    "claim_nocoins": ("У автора закончились монеты, анкета на паузе. Загляните позже.",
                      "В автора закінчилися монети, анкета на паузі. Загляньте пізніше.",
                      "The author is out of coins, the listing is paused. Check back later."),
    "claim_limit": ("Слишком много открытых заявок ({n}). Дождитесь решения по ним.",
                    "Забагато відкритих заявок ({n}). Дочекайтесь рішень по них.", "Too many open claims ({n}). Wait for the decisions."),
    "claim_pair": ("По этому автору заявка уже открыта. Дождитесь ответа.",
                   "По цьому автору заявка вже відкрита. Дочекайтесь відповіді.",
                   "A claim for this author is already open. Wait for the answer."),
    "claim_repeat": ("Вы уже выполняли это задание.", "Ви вже виконували це завдання.", "You have already done this task."),
    "claim_cool": ("Лимит для этого автора: {n} за {d} дн. Следующее задание можно выполнить с {until}.",
                   "Ліміт для цього автора: {n} за {d} дн. Наступне завдання можна виконати з {until}.",
                   "Limit for this author: {n} in {d} days. You can do another task from {until}."),
    "claim_newbie": ("Новые аккаунты могут подать не больше {n} заявок в сутки. Попробуйте завтра.",
                     "Нові акаунти можуть подати не більше {n} заявок на добу. Спробуйте завтра.",
                     "New accounts can send up to {n} claims a day. Try again tomorrow."),
    "no_coins_new": ("🔒 <b>Нужна свободная монета</b>\n\nЧтобы создать анкету, нужно хотя бы 1 🪙 свободных. Сейчас у вас: {f}.\n\nМонеты дают за чужие задания: откройте каталог, выполните задание, и после подтверждения автора монета ваша.",
                     "🔒 <b>Потрібна вільна монета</b>\n\nЩоб створити анкету, потрібно хоча б 1 🪙 вільних. Зараз у вас: {f}.\n\nМонети дають за чужі завдання: відкрийте каталог, виконайте завдання, і після підтвердження автора монета ваша.",
                     "🔒 <b>You need an available coin</b>\n\nTo create a listing you need at least 1 🪙 available. You have: {f}.\n\nYou earn coins by doing other people's tasks: open the catalog, complete a task, and the coin is yours once the author confirms."),
    "rules_text": ("⚖️ <b>Правила взаимных рефералов</b>\n\n1. Задание — реальная регистрация по ссылке автора. Фейки запрещены.\n2. За выполненное задание вы получаете монеты 🪙, за задания по вашим анкетам — платите. Без свободных монет анкета на паузе, а новую не создать.\n3. У автора {hours} ч. на ответ. Без ответа заявка засчитывается сама.\n4. Фейк, подтверждённый администратором: штраф −{pen} 🪙.\n5. Выполнять задания самому себе со второго аккаунта нельзя: за это бан.{sub}\n\nНажимая «Согласен», вы принимаете эти правила.",
                   "⚖️ <b>Правила взаємних рефералів</b>\n\n1. Завдання — реальна реєстрація за посиланням автора. Фейки заборонені.\n2. За виконане завдання ви отримуєте монети 🪙, за завдання за вашими анкетами — платите. Без вільних монет анкета на паузі, а нову не створити.\n3. Автор має {hours} год. на відповідь. Без відповіді заявка зараховується сама.\n4. Фейк, підтверджений адміністратором: штраф −{pen} 🪙.\n5. Виконувати завдання самому собі з другого акаунта не можна: за це бан.{sub}\n\nНатискаючи «Погоджуюсь», ви приймаєте ці правила.",
                   "⚖️ <b>Mutual referral rules</b>\n\n1. A task is a real sign-up through the author's link. Fakes are not allowed.\n2. You earn coins 🪙 for completed tasks and pay coins for tasks done on your listings. With no available coins your listing pauses and you can't create a new one.\n3. The author has {hours} hours to answer. No answer and the claim counts automatically.\n4. A fake confirmed by an admin: penalty −{pen} 🪙.\n5. Doing tasks for yourself from a second account is not allowed and leads to a ban.{sub}\n\nBy tapping “I agree” you accept these rules."),
    "rt_main": ("👤 <b>Ваш профиль</b>\n\n🪙 Монеты: <b>{c}</b> · свободно {f}\n🏆 Рейтинг (выполнено заданий): {r}\n👍 Подтверждаете работы: {p}\n⚠️ Фейков: {fk}",
                "👤 <b>Ваш профіль</b>\n\n🪙 Монети: <b>{c}</b> · вільно {f}\n🏆 Рейтинг (виконано завдань): {r}\n👍 Погоджуєте роботи: {p}\n⚠️ Фейків: {fk}",
                "👤 <b>Your profile</b>\n\n🪙 Coins: <b>{c}</b> · available {f}\n🏆 Rating (tasks completed): {r}\n👍 You approve: {p}\n⚠️ Fakes: {fk}"),
    "rt_what_text": ("❓ <b>Как это работает</b>\n\n🪙 Монеты — валюта бота. Подробнее в разделе «Монеты».\n🏆 Рейтинг — сколько заданий вы выполнили. Растёт только от честных заданий.\n👍 Процент — сколько заявок вы подтвердили, а не отклонили.",
                     "❓ <b>Як це працює</b>\n\n🪙 Монети — валюта бота. Детальніше в розділі «Монети».\n🏆 Рейтинг — скільки завдань ви виконали. Росте лише від чесних завдань.\n👍 Відсоток — скільки заявок ви погодили, а не відхилили.",
                     "❓ <b>How it works</b>\n\n🪙 Coins are the bot's currency. See the “Coins” section.\n🏆 Rating: how many tasks you completed. It grows only from honest tasks.\n👍 Percentage: how many claims you approved versus declined."),
    "coins_main": ("🪙 <b>Мои монеты</b>\n\nВсего: <b>{c}</b>\n🔒 В резерве под заявки: {h}\n✅ Свободно: <b>{f}</b>{warn}\n\n<b>Последние операции</b>\n{tx}",
                   "🪙 <b>Мої монети</b>\n\nУсього: <b>{c}</b>\n🔒 У резерві під заявки: {h}\n✅ Вільно: <b>{f}</b>{warn}\n\n<b>Останні операції</b>\n{tx}",
                   "🪙 <b>My coins</b>\n\nTotal: <b>{c}</b>\n🔒 Reserved for claims: {h}\n✅ Available: <b>{f}</b>{warn}\n\n<b>Recent activity</b>\n{tx}"),
    "coins_warn": ("\n\n⏸ Свободных монет нет: анкеты на паузе. Выполните задание из каталога.",
                   "\n\n⏸ Вільних монет немає: анкети на паузі. Виконайте завдання з каталогу.",
                   "\n\n⏸ No available coins: your listings are paused. Complete a task from the catalog."),
    "coins_how": ("❓ <b>Как работают монеты</b>\n\n🪙 Вы получаете монеты, когда выполняете чужие задания и автор их подтверждает (или заявка засчитывается автоматически).\n💸 Вы платите тем, кто выполнил ваше задание. Цену 1–{mx} 🪙 вы выбираете в «Мои анкеты».\n🔒 Когда на вашу анкету подают заявку, оплата резервируется. Если заявку признают фейком, монеты вернутся.\n⏸ Если свободных монет меньше цены, анкета на паузе и вернётся в каталог сама после пополнения.\n➕ Новую анкету можно создать, только если есть свободная монета.\n⚠️ За фейк — штраф −{pen} 🪙.{boost}{invite}{fee}{sub}",
                  "❓ <b>Як працюють монети</b>\n\n🪙 Ви отримуєте монети, коли виконуєте чужі завдання і автор їх підтверджує (або заявка зараховується автоматично).\n💸 Ви платите тим, хто виконав ваше завдання. Ціну 1–{mx} 🪙 ви обираєте в «Мої анкети».\n🔒 Коли на вашу анкету подають заявку, оплата резервується. Якщо заявку визнають фейком, монети повернуться.\n⏸ Якщо вільних монет менше за ціну, анкета на паузі й повернеться в каталог сама після поповнення.\n➕ Нову анкету можна створити, лише якщо є вільна монета.\n⚠️ За фейк — штраф −{pen} 🪙.{boost}{invite}{fee}{sub}",
                  "❓ <b>How coins work</b>\n\n🪙 You earn coins when you complete other people's tasks and the author confirms (or the claim counts automatically).\n💸 You pay those who complete your task. Set the price, 1–{mx} 🪙, in “My listings”.\n🔒 When someone claims your listing, the payment is reserved. If the claim is ruled fake, the coins come back.\n⏸ If your available coins are below the price, the listing pauses and returns to the catalog on its own after a top-up.\n➕ You can create a new listing only with an available coin.\n⚠️ A fake costs −{pen} 🪙.{boost}{invite}{fee}{sub}"),
    "how_boost": ("\n🚀 Монеты можно потратить на подъём анкеты в топ: {n} 🪙 за {h} ч.", "\n🚀 Монети можна витратити на підняття анкети в топ: {n} 🪙 за {h} год.",
                  "\n🚀 Spend coins to boost a listing to the top: {n} 🪙 for {h} h."),
    "how_invite": ("\n🤝 Пригласите друга: +{n} 🪙, когда его задания подтвердят другие авторы, кроме вас (нужно авторов: {k}).",
                   "\n🤝 Запросіть друга: +{n} 🪙, коли його завдання підтвердять інші автори, крім вас (потрібно авторів: {k}).",
                   "\n🤝 Invite a friend: +{n} 🪙 once authors other than you confirm their tasks ({k} authors needed)."),
    "how_fee": ("\n🏦 Комиссия бота: {n}% от оплаты, исполнитель всегда получает минимум 1 🪙.",
                "\n🏦 Комісія бота: {n}% від оплати, виконавець завжди отримує щонайменше 1 🪙.",
                "\n🏦 Bot fee: {n}% of the payment; the executor always gets at least 1 🪙."),
    "tx_none": ("Пока операций нет.", "Поки операцій немає.", "No activity yet."),
    "invite_text": ("🤝 <b>Пригласите друга</b>\n\n{bonus}Отправьте другу ссылку:\n<code>{link}</code>\n\nПриглашено: {a} · бонус получен: {b}",
                    "🤝 <b>Запросіть друга</b>\n\n{bonus}Надішліть другу посилання:\n<code>{link}</code>\n\nЗапрошено: {a} · бонус отримано: {b}",
                    "🤝 <b>Invite a friend</b>\n\n{bonus}Send your friend this link:\n<code>{link}</code>\n\nInvited: {a} · bonus earned: {b}"),
    "invite_bonus": ("Вы получите +{n} 🪙, когда задания друга подтвердят разные авторы, кроме вас (нужно авторов: {k}).\n\n",
                     "Ви отримаєте +{n} 🪙, коли завдання друга підтвердять різні автори, крім вас (потрібно авторів: {k}).\n\n",
                     "You get +{n} 🪙 when different authors, other than you, confirm your friend's tasks ({k} authors needed).\n\n"),
    "notif_head": ("🔔 <b>Уведомления</b>\n\nВыберите, что присылать. Заявки на ваши анкеты, напоминания о дедлайне, споры и сообщения администрации приходят всегда, иначе можно пропустить автозачёт.",
                   "🔔 <b>Сповіщення</b>\n\nОберіть, що надсилати. Заявки на ваші анкети, нагадування про дедлайн, спори й повідомлення адміністрації приходять завжди, інакше можна пропустити автозарахування.",
                   "🔔 <b>Notifications</b>\n\nChoose what to receive. Claims on your listings, deadline reminders, disputes and messages from the admins always arrive, or you could miss the automatic count."),
    "nt_claims": ("Результаты моих заявок", "Результати моїх заявок", "Results of my claims"),
    "nt_coins": ("Списания и остаток монет", "Списання і залишок монет", "Coin payments and balance"),
    "nt_listing": ("Пауза и срок анкет", "Пауза і термін анкет", "Listing pause and expiry"),
    "nt_news": ("Новости и рассылки", "Новини й розсилки", "News and announcements"),
    "nt_digest": ("Подборка новых анкет (раз в день)", "Добірка нових анкет (раз на день)", "New listings digest (daily)"),
    "rt_top_title": ("🥇 <b>Топ по рейтингу</b>\n\n", "🥇 <b>Топ за рейтингом</b>\n\n", "🥇 <b>Rating top</b>\n\n"),
    "rt_top_empty": ("Пока пусто.", "Поки порожньо.", "Nothing here yet."),
    "cat_head": ("🔎 <b>Каталог</b>\n───────────\nЧто ищем сегодня? За каждое задание вы получаете монеты 🪙.",
                 "🔎 <b>Каталог</b>\n───────────\nЩо шукаємо сьогодні? За кожне завдання ви отримуєте монети 🪙.",
                 "🔎 <b>Catalog</b>\n───────────\nWhat are we looking for today? Every task earns you coins 🪙."),
    "new_head": ("➕ <b>Новая анкета</b>\n───────────\nШаг 1 из 4: выберите категорию",
                 "➕ <b>Нова анкета</b>\n───────────\nКрок 1 з 4: оберіть категорію",
                 "➕ <b>New listing</b>\n───────────\nStep 1 of 4: choose a category"),
    "check": ("✅ Я подписался", "✅ Я підписався", "✅ I subscribed"),
    "hint": ("Если кнопка не открывается — автор скрыл профиль.", "Якщо кнопка не відкривається — автор сховав профіль.",
             "If the button doesn't open, the author hid their profile."),
    "pct_fmt": ("{p}% из {n} решений", "{p}% з {n} рішень", "{p}% of {n} decisions"),
    "pct_none": ("ещё нет решений", "ще немає рішень", "no decisions yet"),
    "card_info": ("💰 Оплата: <b>{n} 🪙</b>\n🏆 Рейтинг автора: {r} · 👍 Подтверждает: {p}\n📸 Скриншотов: {s}",
                  "💰 Оплата: <b>{n} 🪙</b>\n🏆 Рейтинг автора: {r} · 👍 Погоджує: {p}\n📸 Скрінів: {s}",
                  "💰 Pay: <b>{n} 🪙</b>\n🏆 Author rating: {r} · 👍 Approves: {p}\n📸 Screenshots: {s}"),
    "shots_1": ("1 (после выполнения)", "1 (після виконання)", "1 (after completing)"),
    "shots_2": ("2 (до запуска и после)", "2 (до запуску і після)", "2 (before and after)"),
    "saved_ver": ("✅ Анкета опубликована!\n\n🤖 Бот — администратор канала, поэтому подписку проверяет он сам: исполнитель получает оплату сразу, без скриншотов и вашего подтверждения.{w}\n\nЗа каждое выполненное задание вы платите {p} 🪙. Цену можно изменить в «Мои анкеты».",
                  "✅ Анкету опубліковано!\n\n🤖 Бот — адміністратор каналу, тож підписку перевіряє він сам: виконавець отримує оплату одразу, без скриншотів і вашого підтвердження.{w}\n\nЗа кожне виконане завдання ви платите {p} 🪙. Ціну можна змінити в «Мої анкети».",
                  "✅ Listing published!\n\n🤖 The bot is an admin of the channel, so it checks the subscription itself: the executor is paid right away, with no screenshots and no confirmation from you.{w}\n\nYou pay {p} 🪙 for each completed task. Change the price in “My listings”."),
    "ver_watch": (" Если исполнитель отпишется в течение {d} дн., оплата вернётся вам.",
                  " Якщо виконавець відпишеться протягом {d} дн., оплата повернеться вам.",
                  " If the executor unsubscribes within {d} days, the payment comes back to you."),
    "chan_hint": ("📢 Чтобы подписки проверял бот, сделайте его администратором канала и нажмите «Проверить бота» в «Мои анкеты». Пока исполнители присылают скриншоты.",
                  "📢 Щоб підписки перевіряв бот, зробіть його адміністратором каналу й натисніть «Перевірити бота» в «Мої анкети». Поки виконавці надсилають скриншоти.",
                  "📢 To have the bot check subscriptions, make it an admin of the channel and tap “Check the bot” in “My listings”. Until then executors send screenshots."),
    "b_recheck": ("🔄 Проверить бота в канале", "🔄 Перевірити бота в каналі", "🔄 Check the bot in the channel"),
    "recheck_ok": ("✅ Бот — админ канала. Теперь подписки проверяются автоматически.",
                   "✅ Бот — адмін каналу. Тепер підписки перевіряються автоматично.",
                   "✅ The bot is an admin of the channel. Subscriptions are now checked automatically."),
    "recheck_no": ("Бот не нашёл себя среди админов. Канал должен быть публичным, а бот — администратором. Проверьте и повторите.",
                   "Бот не знайшов себе серед адмінів. Канал має бути публічним, а бот — адміністратором. Перевірте й повторіть.",
                   "The bot could not find itself among the admins. The channel must be public and the bot an administrator. Check and try again."),
    "tag_bot": ("🤖 подписку проверяет бот", "🤖 підписку перевіряє бот", "🤖 bot checks the subscription"),
    "shots_bot": ("0 (подписку проверяет бот)", "0 (підписку перевіряє бот)", "0 (the bot checks the subscription)"),
    "dup_link": ("Анкета с этой ссылкой уже есть. Дубликаты не допускаются.",
                 "Анкета з цим посиланням уже є. Дублікати не допускаються.",
                 "A listing with this link already exists. Duplicates are not allowed."),
    "listings_max": ("Лимит анкет: {n}. Удалите одну из существующих, чтобы создать новую.",
                     "Ліміт анкет: {n}. Видаліть одну з наявних, щоб створити нову.",
                     "Listing limit: {n}. Delete an existing one to create a new one."),
    "claim_unsub_block": ("Вы слишком часто отписывались от каналов ({n}). Задания на подписку для вас закрыты.",
                          "Ви надто часто відписувалися від каналів ({n}). Завдання на підписку для вас закриті.",
                          "You unsubscribed from channels too often ({n}). Subscription tasks are closed for you."),
    "chan_not_sub": ("Подписка не найдена. Откройте ссылку, подпишитесь и нажмите «Выполнить» ещё раз.",
                     "Підписку не знайдено. Відкрийте посилання, підпишіться й натисніть «Виконати» ще раз.",
                     "Subscription not found. Open the link, subscribe and tap “Complete” again."),
    "chan_err": ("Не удалось проверить подписку. Попробуйте через минуту.",
                 "Не вдалося перевірити підписку. Спробуйте через хвилину.",
                 "Could not check the subscription. Try again in a minute."),
    "chan_off_now": ("Автопроверка этого канала только что отключилась. Нажмите «Выполнить» ещё раз: понадобится скриншот.",
                     "Автоперевірка цього каналу щойно вимкнулась. Натисніть «Виконати» ще раз: знадобиться скриншот.",
                     "Automatic checking for this channel just switched off. Tap “Complete” again: a screenshot is needed."),
    "sub_paid": ("✅ Подписка подтверждена: +{n} 🪙.{w}", "✅ Підписку підтверджено: +{n} 🪙.{w}",
                 "✅ Subscription confirmed: +{n} 🪙.{w}"),
    "sub_watch": ("\n\n⚠️ Не отписывайтесь {d} дн.: иначе монеты спишут и добавят штраф {p} 🪙.",
                  "\n\n⚠️ Не відписуйтесь {d} дн.: інакше монети знімуть і додадуть штраф {p} 🪙.",
                  "\n\n⚠️ Don't unsubscribe for {d} days: otherwise the coins are taken back plus a {p} 🪙 penalty."),
    "ver_note": (" (подписку проверил бот)", " (підписку перевірив бот)", " (subscription verified by the bot)"),
    "n_unsub": ("↩️ Вы отписались от канала по заданию «{t}». Снято {r} 🪙, штраф {p} 🪙. Свободно: {f} 🪙.{x}",
                "↩️ Ви відписалися від каналу за завданням «{t}». Знято {r} 🪙, штраф {p} 🪙. Вільно: {f} 🪙.{x}",
                "↩️ You unsubscribed from the channel for the task “{t}”. {r} 🪙 taken back, penalty {p} 🪙. Available: {f} 🪙.{x}"),
    "n_unsub_refund": ("↩️ Исполнитель отписался от канала по анкете «{t}». Оплата {n} 🪙 вернулась вам. Свободно: {f} 🪙.",
                       "↩️ Виконавець відписався від каналу за анкетою «{t}». Оплата {n} 🪙 повернулась вам. Вільно: {f} 🪙.",
                       "↩️ The executor unsubscribed from the channel on your listing “{t}”. The payment of {n} 🪙 is back to you. Available: {f} 🪙."),
    "n_unsub_block": ("\n\n🚫 Слишком много отписок ({n}): задания на подписку для вас закрыты.",
                      "\n\n🚫 Забагато відписок ({n}): завдання на підписку для вас закриті.",
                      "\n\n🚫 Too many unsubscribes ({n}): subscription tasks are closed for you."),
    "n_chan_lost": ("⚠️ Бот потерял права администратора в канале анкеты «{t}». Автопроверка подписок выключена, заявки идут по скриншотам. Верните боту права и нажмите «Проверить бота» в «Мои анкеты».",
                    "⚠️ Бот втратив права адміністратора в каналі анкети «{t}». Автоперевірку підписок вимкнено, заявки йдуть зі скриншотами. Поверніть боту права й натисніть «Перевірити бота» в «Мої анкети».",
                    "⚠️ The bot lost its admin rights in the channel of the listing “{t}”. Automatic checking is off and claims go through screenshots. Give the bot its rights back and tap “Check the bot” in “My listings”."),
    "tk_unsub": ("↩️ Отписка (монеты сняты)", "↩️ Відписка (монети знято)", "↩️ Unsubscribed (coins taken back)"),
    "rules_sub": ("\n6. Подписка на канал: если бот — админ канала, он проверяет её сам и платит сразу. Отписались в течение {d} дн. — монеты снимаются и добавляется штраф −{p} 🪙. После {l} отписок задания на подписку закрываются.",
                  "\n6. Підписка на канал: якщо бот — адмін каналу, він перевіряє її сам і платить одразу. Відписалися протягом {d} дн. — монети знімаються і додається штраф −{p} 🪙. Після {l} відписок завдання на підписку закриваються.",
                  "\n6. Channel subscription: if the bot is an admin of the channel, it checks the subscription itself and pays at once. Unsubscribe within {d} days and the coins are taken back plus a −{p} 🪙 penalty. After {l} unsubscribes subscription tasks are closed."),
    "how_sub": ("\n📢 Подписки на каналы проверяет бот (если он админ канала): оплата сразу. Отписка в течение {d} дн.: монеты снимаются, штраф −{p} 🪙, автору возвращается оплата.",
                "\n📢 Підписки на канали перевіряє бот (якщо він адмін каналу): оплата одразу. Відписка протягом {d} дн.: монети знімаються, штраф −{p} 🪙, автору повертається оплата.",
                "\n📢 The bot checks channel subscriptions (if it is an admin of the channel): paid at once. Unsubscribing within {d} days: coins are taken back, penalty −{p} 🪙, the payment returns to the author."),
    "draft_head": ("👀 Предпросмотр анкеты", "👀 Попередній перегляд анкети", "👀 Listing preview"),
    "draft_price": ("Оплата: {p} 🪙 за задание. Анкета появится в каталоге после публикации.", "Оплата: {p} 🪙 за завдання. Анкета з’явиться в каталозі після публікації.", "Payment: {p} 🪙 per task. The listing appears in the catalog when you publish it."),
    "b_publish": ("✅ Опубликовать", "✅ Опублікувати", "✅ Publish"),
    "draft_old": ("Этот предпросмотр больше не актуален.", "Цей попередній перегляд уже неактуальний.", "This preview is no longer current."),
    "draft_no_coins": ("Для публикации нужна хотя бы 1 🪙 свободная. Черновик сохранён.",
                       "Для публікації потрібна хоча б 1 🪙 вільна. Чернетку збережено.",
                       "You need at least 1 🪙 available to publish. Your draft is saved."),
    "edit_title": ("✏️ Название", "✏️ Назва", "✏️ Title"),
    "edit_desc": ("✏️ Описание", "✏️ Опис", "✏️ Description"),
    "edit_link": ("✏️ Ссылка", "✏️ Посилання", "✏️ Link"),
    "ask_title": ("Отправьте название (до 60 символов).", "Надішліть назву (до 60 символів).", "Send the title (up to 60 characters)."),
    "ask_desc": ("Отправьте описание (до 300 символов) или «-», чтобы очистить его.", "Надішліть опис (до 300 символів) або «-», щоб очистити його.", "Send the description (up to 300 characters), or “-” to clear it."),
    "ask_link": ("Отправьте новую реферальную ссылку.", "Надішліть нове реферальне посилання.", "Send the new referral link."),
    "mine_button": ("📋 К моим анкетам", "📋 До моїх анкет", "📋 Back to my listings"),
    "owner_pause": ("⏸ Поставить на паузу", "⏸ Поставити на паузу", "⏸ Pause"),
    "owner_resume": ("▶️ Снять с паузы", "▶️ Зняти з паузи", "▶️ Resume"),
    "owner_paused": ("⏸ Пауза владельца", "⏸ Пауза власника", "⏸ Paused by owner"),
    "listing_uneditable": ("Эта анкета сейчас недоступна для изменений.", "Ця анкета зараз недоступна для змін.", "This listing cannot be changed right now."),
    "listing_link_busy": ("Ссылку можно изменить, когда открытые заявки будут рассмотрены.", "Посилання можна змінити, коли відкриті заявки розглянуть.", "The link can be changed after the open claims are resolved."),
    "listing_edited": ("✅ Анкета обновлена.", "✅ Анкету оновлено.", "✅ Listing updated."),
    "task_id": ("Заявка #{n}", "Заявка №{n}", "Claim #{n}"),
    "task_disputed": ("⚖️ На рассмотрении администратора", "⚖️ На розгляді адміністратора", "⚖️ Waiting for an administrator"),
    "task_watching": ("🔎 Подписка под наблюдением", "🔎 Підписка під наглядом", "🔎 Subscription under review"),
    "task_expired": ("⌛ Срок заявки истёк", "⌛ Строк заявки минув", "⌛ Claim expired"),
    "task_retry": ("Проверка прервалась. Если анкета доступна, задание можно выполнить заново.", "Перевірка перервалася. Якщо анкета доступна, завдання можна виконати знову.", "The check was interrupted. If the listing is available, you can retry the task."),
    "task_missing": ("Заявка не найдена.", "Заявку не знайдено.", "Claim not found."),
    "task_created": ("Подана: {date}", "Подана: {date}", "Submitted: {date}"),
    "task_author_due": ("Ожидаемый срок проверки автором: {date}", "Очікуваний строк перевірки автором: {date}", "Expected author review deadline: {date}"),
    "task_admin_due": ("Срок рассмотрения спора: {date}", "Строк розгляду спору: {date}", "Dispute review deadline: {date}"),
    "task_watch_due": ("Плановое окончание наблюдения: {date}", "Заплановане завершення нагляду: {date}", "Scheduled end of the subscription watch: {date}"),
    "task_reserved": ("Зарезервировано у автора: {n} 🪙", "Зарезервовано в автора: {n} 🪙", "Reserved from the author: {n} 🪙"),
    "task_paid_amount": ("Начислено: {n} 🪙", "Нараховано: {n} 🪙", "Paid: {n} 🪙"),
    "task_reason": ("Причина спора: {reason}", "Причина спору: {reason}", "Dispute reason: {reason}"),
    "tx_listing_ref": ("анкета #{n}", "анкета №{n}", "listing #{n}"),
    "cat_back": ("◀️ К анкете", "◀️ До анкети", "◀️ Back to listing"),
    "cat_wallet": ("🪙 Мой баланс", "🪙 Мій баланс", "🪙 My balance"),
    "cat_author": ("👤 Об авторе", "👤 Про автора", "👤 About the author"),
    "author_summary": ("👤 <b>Автор анкеты</b> · {who}\n🏆 Рейтинг: {r}\n👍 Подтверждает: {p}", "👤 <b>Автор анкети</b> · {who}\n🏆 Рейтинг: {r}\n👍 Підтверджує: {p}", "👤 <b>Listing author</b> · {who}\n🏆 Rating: {r}\n👍 Approval rate: {p}"),
    "card_task": ("1. <b>Задание</b>\n{d}", "1. <b>Завдання</b>\n{d}", "1. <b>Task</b>\n{d}"),
    "card_no_desc": ("Откройте ссылку и выполните задание сервиса.", "Відкрийте посилання й виконайте завдання сервісу.", "Open the link and complete the service’s task."),
    "card_sub_desc": ("Откройте канал и подпишитесь.", "Відкрийте канал і підпишіться.", "Open the channel and subscribe."),
    "card_proof": ("2. <b>Подтверждение</b> · {s}", "2. <b>Підтвердження</b> · {s}", "2. <b>Proof</b> · {s}"),
    "card_proof_one": ("1 скриншот после выполнения", "1 скриншот після виконання", "1 screenshot after completion"),
    "card_proof_two": ("2 скриншота: до и после выполнения", "2 скриншоти: до й після виконання", "2 screenshots: before and after completion"),
    "card_proof_bot": ("бот проверит подписку", "бот перевірить підписку", "the bot checks your subscription"),
    "card_pay": ("3. <b>Оплата</b> · {n} 🪙", "3. <b>Оплата</b> · {n} 🪙", "3. <b>Reward</b> · {n} 🪙"),
    "card_sub_watch": ("4. <b>Наблюдение</b> · сохраняйте подписку {d} дн. после оплаты", "4. <b>Нагляд</b> · залишайтеся підписаними {d} дн. після оплати", "4. <b>Subscription watch</b> · stay subscribed for {d} days after payment"),
    "card_author_info": ("🏆 Рейтинг автора: {r} · 👍 Подтверждает: {p}", "🏆 Рейтинг автора: {r} · 👍 Підтверджує: {p}", "🏆 Author rating: {r} · 👍 Approval rate: {p}"),
    "proof_review": ("📸 <b>Скриншот {n} из {total}</b>\nПроверьте доказательства. Автор получит их после нажатия «Отправить заявку».", "📸 <b>Скриншот {n} із {total}</b>\nПеревірте докази. Автор отримає їх після натискання «Надіслати заявку».", "📸 <b>Screenshot {n} of {total}</b>\nCheck your proof. The author receives it when you tap “Submit claim”."),
    "proof_replace": ("🔄 Заменить этот скриншот", "🔄 Замінити цей скриншот", "🔄 Replace this screenshot"),
    "proof_replace_ask": ("Пришлите новый скриншот {n} из {total}.", "Надішліть новий скриншот {n} із {total}.", "Send a new screenshot for {n} of {total}."),
    "proof_prev": ("◀️ К скриншоту", "◀️ До скриншота", "◀️ Back to screenshot"),
    "proof_submit": ("✅ Отправить заявку", "✅ Надіслати заявку", "✅ Submit claim"),
    "proof_stale": ("Этот просмотр больше не актуален.", "Цей перегляд уже неактуальний.", "This preview is no longer current."),
    "claim_open": ("📋 Открыть заявку", "📋 Відкрити заявку", "📋 Open claim"),
    "claim_charge": ("Оплачено из ваших монет: {n} 🪙", "Оплачено з ваших монет: {n} 🪙", "Paid from your balance: {n} 🪙"),
    "wallet_held": ("🔒 Монеты в резерве", "🔒 Монети в резерві", "🔒 Reserved coins"),
    "wallet_held_title": ("🔒 <b>Монеты в резерве</b> · {n} 🪙\nОткройте заявку, чтобы увидеть статус и сроки.", "🔒 <b>Монети в резерві</b> · {n} 🪙\nВідкрийте заявку, щоб побачити статус і строки.", "🔒 <b>Reserved coins</b> · {n} 🪙\nOpen a claim to see its status and deadlines."),
    "wallet_held_empty": ("Сейчас нет монет в резерве.", "Зараз немає монет у резерві.", "You have no coins reserved right now."),
    "wallet_back": ("◀️ К монетам", "◀️ До монет", "◀️ Back to coins"),
    "hold_back": ("◀️ К резерву", "◀️ До резерву", "◀️ Back to reserved coins"),
    "find_task": ("🔎 Найти задание", "🔎 Знайти завдання", "🔎 Find a task"),
    "open_channel": ("📢 Открыть канал", "📢 Відкрити канал", "📢 Open channel"),
    "check_again": ("🔄 Проверить ещё раз", "🔄 Перевірити ще раз", "🔄 Check again"),
    "edit_link_now": ("✏️ Изменить ссылку", "✏️ Змінити посилання", "✏️ Change link"),
    "resume_draft": ("📝 К черновику", "📝 До чернетки", "📝 Back to draft"),
}

# Coin transaction labels for the history screens
TX = {
    "earn": ("задание выполнено", "завдання виконано", "task completed"),
    "pay": ("оплата задания", "оплата завдання", "task payment"),
    "fake": ("штраф за фейк", "штраф за фейк", "fake penalty"),
    "admin": ("администрация", "адміністрація", "admins"),
    "boost": ("подъём анкеты", "підняття анкети", "listing boost"),
    "invite": ("бонус за друга", "бонус за друга", "friend bonus"),
    "start": ("стартовый бонус", "стартовий бонус", "welcome bonus"),
    "migrate": ("перенос баланса", "перенесення балансу", "balance transfer"),
    "unsub": ("отписка: монеты сняты", "відписка: монети знято", "unsubscribed: coins taken back"),
    "unsub_fine": ("штраф за отписку", "штраф за відписку", "unsubscribe penalty"),
    "unsub_refund": ("возврат за отписку", "повернення за відписку", "unsubscribe refund"),
}

# Notification categories a user can turn off. Everything else is critical and always delivered.
NOTIF_KEYS = ("claims", "coins", "listing", "news", "digest")


def t(lang, key, **kw):
    s = T[key][LANGS.index(lang)]
    return s.format(**kw) if kw else s


def tx_label(lang, kind):
    return TX.get(kind, (kind,) * 3)[LANGS.index(lang)]


# ---------- SETTINGS (cached for 60 s) ----------
DEFAULTS = {"ttl_days": "30", "report_threshold": "3", "sub_required": "0", "sub_channel": "",
            "welcome_ru": "", "welcome_uk": "", "welcome_en": "",
            "claim_hours": "12", "open_claims_max": "3", "pair_cooldown_days": "7", "pair_claims_max": "3",
            "penalty_per_strike": "3", "disputes_per_10": "5",
            "price_max": "3", "start_coins": "0", "fee_pct": "0", "boost_price": "3", "boost_hours": "24",
            "invite_bonus": "1", "invite_tasks": "3", "new_days": "3", "new_daily_claims": "5",
            "watch_days": "3", "unsub_penalty": "2", "unsub_limit": "3", "listings_max": "5"}
NUM_KEYS = ("ttl_days", "report_threshold", "claim_hours", "open_claims_max", "pair_cooldown_days", "pair_claims_max",
            "penalty_per_strike", "disputes_per_10", "price_max", "start_coins", "fee_pct", "boost_price",
            "boost_hours", "invite_bonus", "invite_tasks", "new_days", "new_daily_claims",
            "watch_days", "unsub_penalty", "unsub_limit", "listings_max")
_set_cache, _set_ts = {}, 0.0


async def _load_settings():
    global _set_ts
    rows = await db.fetch("select key, value from settings")
    _set_cache.clear()
    _set_cache.update({x["key"]: x["value"] for x in rows})
    _set_ts = time.monotonic()


async def setting(k):
    if time.monotonic() - _set_ts > 60:
        await _load_settings()
    v = _set_cache.get(k)
    return DEFAULTS.get(k, "") if v is None else v


async def num(k):
    try:
        return int(await setting(k))
    except ValueError:
        return int(DEFAULTS.get(k, "0") or 0)


async def set_setting(k, v):
    await db.execute("insert into settings(key,value) values($1,$2) on conflict(key) do update set value=excluded.value", k, v)
    _set_cache[k] = v


async def sub_gate(bot, uid):
    """Returns the channel the user still has to join, or None if no subscription is required."""
    if uid in ADMIN_IDS or await setting("sub_required") != "1":
        return None
    ch = await setting("sub_channel")
    if not ch:
        return None
    try:
        cid = int(ch) if ch.lstrip("-").isdigit() else ch
        m = await bot.get_chat_member(cid, uid)
        return ch if m.status in ("left", "kicked") else None
    except Exception:
        log.exception("subscription check failed (is the bot an admin of the channel?)")
        return None  # fail open, so a misconfigured channel does not lock everyone out


# ---------- FSM STORAGE IN NEON (survives Render restarts) ----------
class PgStorage(BaseStorage):
    """Keeps FSM states in Postgres with a write-through memory cache, so a restart does not lose a half-filled form."""

    def __init__(self):
        self._cache = {}
        self._used = {}  # key -> monotonic time of the last access, for pruning

    @staticmethod
    def _k(key):
        return f"{key.bot_id}:{key.chat_id}:{key.user_id}:{key.thread_id or ''}:{key.destiny}"

    async def _row(self, k):
        self._used[k] = time.monotonic()
        if k not in self._cache:
            r = await db.fetchrow("select state, data::text data from fsm where k=$1", k)
            self._cache[k] = {"state": r["state"] if r else None, "data": json.loads(r["data"]) if r else {}}
        return self._cache[k]

    async def set_state(self, key, state=None):
        await self.set_step(key, state)

    async def set_step(self, key, state, /, **data):
        """Save the next form state and any new fields in one write."""
        k = self._k(key)
        row = await self._row(k)
        s = state.state if isinstance(state, State) else state
        await self._save(k, {"state": s, "data": {**row["data"], **data}})

    async def get_state(self, key):
        return (await self._row(self._k(key)))["state"]

    async def set_data(self, key, data):
        k = self._k(key)
        row = await self._row(k)
        await self._save(k, {"state": row["state"], "data": dict(data)})

    async def get_data(self, key):
        return dict((await self._row(self._k(key)))["data"])

    async def clear(self, key):
        k = self._k(key)
        row = await self._row(k)
        if row["state"] is not None or row["data"]:
            await self._save(k, {"state": None, "data": {}})

    async def _save(self, k, row):
        if row["state"] is None and not row["data"]:
            await db.execute("delete from fsm where k=$1", k)
        else:
            await db.execute("""insert into fsm(k, state, data, updated) values($1,$2,$3::jsonb,now())
                on conflict(k) do update set state=excluded.state, data=excluded.data, updated=now()""",
                             k, row["state"], json.dumps(row["data"], ensure_ascii=False))
        self._cache[k] = row
        self._used[k] = time.monotonic()

    def prune(self, idle=3600):
        """Drops entries nobody touched for an hour. Safe: every write already went to Postgres."""
        edge = time.monotonic() - idle
        for k in [k for k, ts in self._used.items() if ts < edge]:
            self._cache.pop(k, None)
            self._used.pop(k, None)

    async def close(self):
        self._cache.clear()
        self._used.clear()


storage = PgStorage()


# ---------- DB: numbered migrations ----------
M1_BASE = """
create table if not exists users(id bigint primary key, lang text, username text,
  banned boolean not null default false, created timestamptz not null default now());
create table if not exists listings(id serial primary key, owner bigint not null references users(id),
  category text not null, title text not null, descr text not null, link text not null,
  updated timestamptz not null default now(), status text not null default 'active',
  warned boolean not null default false, created timestamptz not null default now());
create table if not exists reports(listing_id int not null references listings(id) on delete cascade,
  reporter bigint not null, created timestamptz not null default now(), primary key(listing_id, reporter));
create table if not exists settings(key text primary key, value text not null);
alter table users add column if not exists last_seen timestamptz;
create table if not exists events(id bigserial primary key, uid bigint not null, kind text not null,
  created timestamptz not null default now());
create index if not exists events_created on events(created);
alter table users add column if not exists rules_ok boolean not null default false;
alter table users add column if not exists given int not null default 0;
alter table users add column if not exists received int not null default 0;
alter table users add column if not exists score int not null default 0;
alter table users add column if not exists strikes int not null default 0;
alter table users add column if not exists penalty_due int not null default 0;
alter table listings add column if not exists rules_hidden boolean not null default false;
create table if not exists claims(id bigserial primary key, listing_id int not null references listings(id) on delete cascade,
  giver bigint not null, receiver bigint not null, proof text not null, status text not null default 'pending',
  created timestamptz not null default now(), decided timestamptz, disputed_at timestamptz);
create index if not exists claims_giver on claims(giver, status);
create index if not exists claims_pair on claims(giver, receiver, status);
alter table listings add column if not exists proof_mode int not null default 1;
alter table claims add column if not exists proof_before text;
alter table claims add column if not exists mid bigint;
alter table claims add column if not exists mid_before bigint;
alter table claims add column if not exists reason text;
create table if not exists chats(uid bigint primary key, status text not null default 'open',
  updated timestamptz not null default now());
create table if not exists chat_msgs(id bigserial primary key, uid bigint not null, from_admin boolean not null,
  text text not null, created timestamptz not null default now());
create index if not exists chat_msgs_uid on chat_msgs(uid, id);
do $$ begin
  if not exists (select 1 from information_schema.columns where table_name='users' and column_name='balance') then
    alter table users add column balance int not null default 0;
    alter table users add column rating int not null default 0;
    alter table users add column fakes int not null default 0;
    update users set balance = given - received - 3*strikes, rating = given, fakes = strikes;
  end if;
end $$;
alter table claims add column if not exists auto boolean not null default false;
alter table users add column if not exists locked boolean not null default false;
alter table claims add column if not exists reminded boolean not null default false;
create table if not exists skips(uid bigint not null, listing_id int not null references listings(id) on delete cascade,
  primary key(uid, listing_id));
create table if not exists support_tickets(id bigserial primary key, uid bigint not null, mid bigint,
  status text not null default 'open', created timestamptz not null default now());
"""

# Coins replace the old balance. Old positive balance becomes coins, debt is forgiven.
M2_COINS = """
alter table users add column if not exists coins int not null default 0;
alter table users add column if not exists notif_off text[] not null default '{}';
alter table users add column if not exists invited_by bigint;
alter table users add column if not exists invite_paid boolean not null default false;
alter table users add column if not exists digest_at timestamptz;
alter table listings add column if not exists price int not null default 1;
alter table listings add column if not exists boosted_until timestamptz;
alter table claims add column if not exists price int not null default 1;
alter table claims add column if not exists reward int;
create table if not exists coin_tx(id bigserial primary key, uid bigint not null, delta int not null, kind text not null,
  claim_id bigint, admin_id bigint, note text, created timestamptz not null default now());
create index if not exists coin_tx_uid on coin_tx(uid, id desc);
create index if not exists claims_receiver on claims(receiver, status);
create index if not exists claims_listing on claims(listing_id, giver);
create index if not exists users_invited on users(invited_by);
create table if not exists fsm(k text primary key, state text, data jsonb not null default '{}',
  updated timestamptz not null default now());
update users set coins = greatest(balance, 0);
insert into coin_tx(uid, delta, kind) select id, coins, 'migrate' from users where coins > 0;
update claims set status='expired', decided=now() where id in (
  select id from (select id, row_number() over (partition by giver, receiver order by id) rn
                  from claims where status in ('pending','disputed')) s where rn > 1);
create unique index if not exists claims_open_pair on claims(giver, receiver) where status in ('pending','disputed');
create or replace function free_coins(p_uid bigint) returns int language sql stable as $fn$
  select coalesce((select coins from users where id = p_uid), 0)
       - coalesce((select sum(price) from claims where receiver = p_uid and status in ('pending','disputed')), 0)::int
$fn$;
update users u set locked = coalesce(free_coins(u.id) < (select min(price) from listings l
  where l.owner = u.id and l.status = 'active'), false);
"""

# Duplicate-screenshot check and broadcasts that survive a restart.
M3_SAFETY = """
alter table claims add column if not exists proof_uid text;
alter table claims add column if not exists proof_before_uid text;
create index if not exists claims_proof_uid on claims(proof_uid) where proof_uid is not null;
create index if not exists claims_proof_before_uid on claims(proof_before_uid) where proof_before_uid is not null;
create table if not exists broadcasts(id bigserial primary key, admin_id bigint not null, text text not null,
  last_uid bigint not null default 0, ok int not null default 0, total int not null default 0,
  status text not null default 'running', runner text, heartbeat timestamptz,
  created timestamptz not null default now(), finished timestamptz);
"""

# Subscription check by the bot (watch after payment), unsubscribe counter, admin journal, duplicate-link index.
M4_WATCH = r"""
alter table listings add column if not exists chan_id bigint;
alter table listings add column if not exists chan_check boolean not null default false;
alter table claims add column if not exists verified boolean not null default false;
alter table claims add column if not exists chan_id bigint;
alter table claims add column if not exists watch_until timestamptz;
alter table claims add column if not exists watch_checked timestamptz;
alter table claims add column if not exists watch_done boolean not null default true;
alter table users add column if not exists unsubs int not null default 0;
create index if not exists claims_watch on claims(watch_checked) where verified and not watch_done;
create index if not exists listings_linkkey on listings((regexp_replace(lower(rtrim(link, '/')), '^https?://(www\.)?', '')));
create table if not exists admin_log(id bigserial primary key, admin_id bigint not null, kind text not null,
  target text, note text, created timestamptz not null default now());
create index if not exists admin_log_id on admin_log(id desc);
"""

M5_LISTINGS = """
alter table listings add column if not exists owner_paused boolean not null default false;
alter table coin_tx add column if not exists listing_id int;
create index if not exists listings_owner_live on listings(owner, id desc) where status<>'deleted';
create index if not exists claims_giver_history on claims(giver, created desc, id desc);
"""

MIGRATIONS = [M1_BASE, M2_COINS, M3_SAFETY, M4_WATCH, M5_LISTINGS]


async def migrate():
    """Applies new migrations in one transaction. The advisory lock keeps two Render instances from racing on deploy."""
    async with db.acquire() as con:
        async with con.transaction():
            await con.execute("select pg_advisory_xact_lock(7314001)")
            await con.execute("create table if not exists schema_version(v int primary key, applied timestamptz not null default now())")
            v = await con.fetchval("select coalesce(max(v), 0) from schema_version")
            for i, sql in enumerate(MIGRATIONS, 1):
                if i > v:
                    await con.execute(sql)
                    await con.execute("insert into schema_version(v) values($1)", i)
                    log.info("migration %s applied", i)


# Listing is visible in the catalog when it is active, the owner is not banned and has enough free coins.
VISIBLE = "l.status='active' and not l.owner_paused and not u.banned and free_coins(l.owner) >= l.price"


async def ban_user(uid):
    """Bans, removes listings and cancels open claims on both sides (reserves go back to the authors).
    Listings are marked deleted instead of being erased, so other users' task history and the coin journal stay intact."""
    await db.execute("insert into users(id, banned) values($1, true) on conflict(id) do update set banned=true", uid)
    await db.execute("update claims set status='rejected', decided=now() where giver=$1 and status in ('pending','disputed')", uid)
    await db.execute("update claims set status='expired', decided=now() where receiver=$1 and status in ('pending','disputed')", uid)
    await db.execute("update listings set status='deleted' where owner=$1", uid)
    await purge_deleted()
    _seen.pop(uid, None)


async def log_event(uid, kind):
    await db.execute("insert into events(uid, kind) values($1, $2)", uid, kind)


CAT_COUNTS_SQL = f"""select l.category, count(*) n
    from listings l join users u on u.id=l.owner where {VISIBLE} group by l.category"""


async def cat_counts():
    rows = await db.fetch(CAT_COUNTS_SQL)
    return {x["category"]: x["n"] for x in rows}


def cat_kb(lang, cb, counts=None):
    """Category picker. cb(key) returns callback data. counts (catalog only) adds listing counts and an 'all' row."""
    def btn(k):
        label = t(lang, "c_" + k)
        if counts is not None:
            n = sum(counts.values()) if k == "all" else counts.get(k, 0)
            label += f" · {n}"
        return B(text=label, callback_data=cb(k))
    rows = [[btn("all")]] if counts is not None else []
    rows += [[btn("bot"), btn("channel")], [btn("other")], [B(text="🏠", callback_data="menu")]]
    return KB(inline_keyboard=rows)


# ---------- COINS ----------
async def free_coins(uid, con=None):
    return await (con or db).fetchval("select free_coins($1)", uid) or 0


async def add_coins(con, uid, delta, kind, claim_id=None, admin_id=None, note=None, *, listing_id=None):
    """Changes coins and writes the journal entry. Pass a connection to keep it inside a transaction."""
    await con.execute("update users set coins = coins + $2 where id=$1", uid, delta)
    await con.execute("insert into coin_tx(uid, delta, kind, claim_id, admin_id, note, listing_id) values($1,$2,$3,$4,$5,$6,$7)",
                      uid, delta, kind, claim_id, admin_id, note, listing_id)


async def invite_due(con, uid, need):
    """Returns the inviter once the friend's tasks were confirmed by `need` different authors.
    The inviter and other people the inviter brought in do not count, so a ring of own accounts can't mint coins."""
    return await con.fetchval("""select u.invited_by from users u join users i on i.id=u.invited_by and not i.banned
        where u.id=$1 and not u.invite_paid and (
          select count(distinct c.receiver) from claims c join users r on r.id=c.receiver
          where c.giver=u.id and c.status='confirmed' and c.watch_done and c.receiver<>u.invited_by
            and r.invited_by is distinct from u.invited_by) >= $2""", uid, need)


def calc_reward(price, fee_pct):
    """What the executor receives. The fee is rounded, but the executor always gets at least 1 coin."""
    if fee_pct <= 0:
        return price
    return max(1, price - (price * fee_pct + 50) // 100)


# ---------- NOTIFICATIONS ----------
async def user_lang(uid):
    lang = await db.fetchval("select lang from users where id=$1", uid)
    return lang if lang in LANGS else "ru"


def claim_open_kb(lang, cid, origin=None):
    suffix = f":{origin}" if origin else ""
    rows = [[B(text=t(lang, "claim_open"), callback_data=f"tc:{cid}{suffix}")]]
    if origin:
        rows.append([catalog_back(lang, origin)])
    return KB(inline_keyboard=rows)


async def notify(bot, uid, key, cat=None, kb=None, img=None, *, claim_id=None, **kw):
    """Sends a localized message. cat is the notification category the user may have turned off; None = always."""
    u = await db.fetchrow("select lang, notif_off, banned from users where id=$1", uid)
    if not u or u["banned"]:
        return False
    if cat and cat in (u["notif_off"] or []):
        return False
    lang = u["lang"] if u["lang"] in LANGS else "ru"
    if claim_id is not None and kb is None:
        kb = claim_open_kb(lang, claim_id)
    try:
        if img:
            await send_screen(bot, uid, img, t(lang, key, **kw), kb)
        else:
            await bot.send_message(uid, t(lang, key, **kw), reply_markup=kb)
        return True
    except TelegramForbiddenError:
        log.info("user %s blocked the bot", uid)
    except Exception as e:
        log.warning("notify %s to %s failed: %s", key, uid, e)
    return False


async def refresh_owner(uid, bot=None):
    """Tracks whether all of the owner's listings are paused (not enough free coins) and tells the owner once per change."""
    r = await db.fetchrow("""select u.locked, free_coins(u.id) f,
        (select min(price) from listings l where l.owner=u.id and l.status='active' and not l.owner_paused) minp
        from users u where u.id=$1""", uid)
    if not r:
        return
    paused = r["minp"] is not None and r["f"] < r["minp"]
    if paused == r["locked"]:
        return
    await db.execute("update users set locked=$2 where id=$1", uid, paused)
    if bot is None or r["minp"] is None:  # no active listings: nothing to tell the owner
        return
    if paused:
        await notify(bot, uid, "n_paused", cat="listing", img="paused", f=r["f"],
                     kb=KB(inline_keyboard=[[B(text=t(await user_lang(uid), "b_cat"), callback_data="cat")]]))
    else:
        await notify(bot, uid, "n_resumed", cat="listing", f=r["f"])


# ---------- CLAIMS: reserve, confirm, reject ----------
class _NoCoins(Exception):
    pass


class _ListingUnavailable(Exception):
    pass


class _DuplicateLink(Exception):
    pass


class _ListingLimit(Exception):
    pass


async def who_label(uid):
    name = await db.fetchval("select username from users where id=$1", uid)
    return f"@{esc(name)}" if name else f"<code>{uid}</code>"


# The Nth newest confirmation sets the next available slot, even if an admin just lowered the limit.
PAIR_RETRY_SQL = """select decided + make_interval(days => $3::int)
    from claims where giver=$1 and receiver=$2 and status='confirmed'
      and $3 > 0 and $4::bigint > 0 and decided > now() - make_interval(days => $3)
    order by decided desc limit 1 offset greatest($4 - 1, 0)"""


async def pair_task_limits():
    return await num("pair_cooldown_days"), await num("pair_claims_max")


def pair_limit_text(lang, retry_at, days, limit):
    return t(lang, "claim_cool", n=limit, d=days, until=task_date(retry_at))


class _PairTaskLimit(Exception):
    pass


async def ensure_pair_task_slot(con, uid, owner, days, limit):
    """Recheck under the same owner lock used to create the claim."""
    if days > 0 and limit > 0:
        retry_at = await con.fetchval(PAIR_RETRY_SQL, uid, owner, days, limit)
        if retry_at:
            raise _PairTaskLimit(retry_at, days, limit)


async def claim_block_reason(uid, x, lang, *, pair_limits=None):
    """Why this user can't claim listing x right now (None = allowed). Also the anti-farm checks."""
    days, limit = pair_limits if pair_limits is not None else await pair_task_limits()
    r = await db.fetchrow(f"""select
        exists(select 1 from claims where giver=$1 and receiver=$2 and status in ('pending','disputed')) pair,
        exists(select 1 from claims where giver=$1 and listing_id=$5 and status <> 'expired') rep,
        (select count(*) from claims where giver=$1 and status in ('pending','disputed')) open_n,
        ({PAIR_RETRY_SQL}) retry_at,
        (select created from users where id=$1) ucreated,
        (select count(*) from claims where giver=$1 and created > now() - interval '1 day') day_n,
        (select unsubs from users where id=$1) unsubs""",
                          uid, x["owner"], days, limit, x["id"])
    ulim = await num("unsub_limit")
    if ulim and (x["category"] == "channel" or x["chan_id"] is not None) and (r["unsubs"] or 0) >= ulim:
        return t(lang, "claim_unsub_block", n=ulim)
    if r["pair"]:
        return t(lang, "claim_pair")
    if r["rep"]:
        return t(lang, "claim_repeat")
    mx = await num("open_claims_max")
    if mx and r["open_n"] >= mx:
        return t(lang, "claim_limit", n=mx)
    if r["retry_at"]:
        return pair_limit_text(lang, r["retry_at"], days, limit)
    now = datetime.now(timezone.utc)
    nd, nl = await num("new_days"), await num("new_daily_claims")
    if nl and r["ucreated"] and r["ucreated"] > now - timedelta(days=nd) and r["day_n"] >= nl:
        return t(lang, "claim_newbie", n=nl)
    if await free_coins(x["owner"]) < x["price"]:
        return t(lang, "claim_nocoins")
    return None


async def owner_stats(uid):
    """How often the owner approves (confirms by hand) versus declines (opens a dispute)."""
    r = await db.fetchrow("""select
        count(*) filter (where status='confirmed' and disputed_at is null and not auto and not verified) ok,
        count(*) filter (where disputed_at is not null) nope
        from claims where receiver=$1""", uid)
    total = r["ok"] + r["nope"]
    return {"ok": r["ok"], "nope": r["nope"], "total": total,
            "pct": round(100 * r["ok"] / total) if total else None}


async def claim_card(cid):
    return await db.fetchrow(
        """select c.id, c.giver, c.receiver, c.proof, c.reason, c.price, l.id lid, l.title
           from claims c join listings l on l.id=c.listing_id where c.id=$1""", cid)


async def owner_state(uid, bot):
    """Refreshes the pause state and warns when only one free coin is left."""
    await refresh_owner(uid, bot)
    r = await db.fetchrow("select locked, free_coins(id) f from users where id=$1", uid)
    if r and not r["locked"] and r["f"] == 1 and await db.fetchval(
            "select exists(select 1 from listings where owner=$1 and status='active' and not owner_paused)", uid):
        await notify(bot, uid, "n_low", cat="coins", f=1)


async def payment_settings():
    return await num("fee_pct"), await num("invite_bonus"), max(1, await num("invite_tasks"))


async def confirm_claim_in_transaction(con, cid, fee, bonus, need, *, auto=False, watch_days=None):
    """Confirm the matching claim and record the payout using the caller's transaction."""
    verified = watch_days is not None
    wd = watch_days or 0
    row = await con.fetchrow("""update claims set status='confirmed', decided=now(), auto=$2,
            watch_until = case when $4 > 0 then now() + make_interval(days => $4) end,
            watch_checked = case when $4 > 0 then now() end,
            watch_done = not ($4 > 0)
        where id=$1 and status in ('pending','disputed') and verified=$3
        returning giver, receiver, price, listing_id""", cid, auto, verified, wd)
    if not row:
        return None
    g, rc, price = row["giver"], row["receiver"], row["price"]
    reward = calc_reward(price, fee)
    title = await con.fetchval("select title from listings where id=$1", row["listing_id"]) or "—"
    await con.execute("update claims set reward=$2 where id=$1", cid, reward)
    await add_coins(con, rc, -price, "pay", cid)
    await add_coins(con, g, reward, "earn", cid)
    await con.execute("update users set rating=rating+1 where id=$1", g)
    inviter = None
    if bonus > 0:
        inviter = await invite_due(con, g, need)
        if inviter and await con.fetchval(
                "update users set invite_paid=true where id=$1 and not invite_paid returning id", g):
            await add_coins(con, inviter, bonus, "invite", cid)
        else:
            inviter = None
    return g, rc, price, reward, title, inviter, cid


async def notify_confirmed(bot, payment, bonus, *, auto=False, forced=False, verified=False):
    """Notify users only after the payment transaction has committed."""
    g, rc, price, reward, title, inviter, cid = payment
    if not verified:  # a verified executor sees the result on the screen of the claim itself
        await notify(bot, g, "claim_ok", cat=None if forced else "claims", claim_id=cid,
                     t=esc(title), n=reward, f=await free_coins(g))
    lang_rc = await user_lang(rc)
    note = t(lang_rc, "auto_note") if auto else (t(lang_rc, "ver_note") if verified else "")
    await notify(bot, rc, "claim_paid", cat=None if forced else "coins", claim_id=cid, n=price, who=await who_label(g), t=esc(title),
                 auto=note, f=await free_coins(rc))
    if inviter:
        await notify(bot, inviter, "n_invite", cat="coins", n=bonus)
        await refresh_owner(inviter, bot)
    await refresh_owner(g, bot)
    await owner_state(rc, bot)


async def apply_confirmed(bot, cid, auto=False, forced=False):
    """Pay for a claim handled by an author, moderator or the ordinary expiry job."""
    fee, bonus, need = await payment_settings()
    async with db.acquire() as con:
        async with con.transaction():
            payment = await confirm_claim_in_transaction(con, cid, fee, bonus, need, auto=auto)
    if payment is None:
        return False
    await notify_confirmed(bot, payment, bonus, auto=auto, forced=forced)
    return True


async def reject_claim(bot, cid):
    """An admin rules the claim fake: the reserve goes back to the author, the executor pays a penalty."""
    per = await num("penalty_per_strike")
    async with db.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("""update claims set status='rejected', decided=now()
                where id=$1 and status in ('pending','disputed') returning giver, receiver, price, listing_id""", cid)
            if not row:
                return False
            title = await con.fetchval("select title from listings where id=$1", row["listing_id"]) or "—"
            await con.execute("update users set fakes=fakes+1 where id=$1", row["giver"])
            if per:
                await add_coins(con, row["giver"], -per, "fake", cid)
    await notify(bot, row["giver"], "claim_fake", claim_id=cid, t=esc(title), n=per)
    await notify(bot, row["receiver"], "claim_refund", claim_id=cid, t=esc(title), n=row["price"])
    await refresh_owner(row["giver"], bot)
    await refresh_owner(row["receiver"], bot)
    return True


async def send_claim_to_author(bot, cid):
    card = await db.fetchrow("""select c.id, c.giver, c.receiver, c.proof, c.mid, c.proof_before, c.mid_before, c.price, l.title
        from claims c join listings l on l.id=c.listing_id where c.id=$1""", cid)
    lang = await user_lang(card["receiver"])
    who = await who_label(card["giver"])
    if "@" in who:
        who += f" (<code>{card['giver']}</code>)"
    try:
        if card["proof_before"]:
            await forward_proof(bot, card["receiver"], card["giver"], card["mid_before"], card["proof_before"])
        await forward_proof(bot, card["receiver"], card["giver"], card["mid"], card["proof"])
        kb = KB(inline_keyboard=[[B(text=t(lang, "yes_btn"), callback_data=f"cf:{cid}"),
                                  B(text=t(lang, "no_btn"), callback_data=f"cd:{cid}")]] + claim_open_kb(lang, cid).inline_keyboard)
        await bot.send_message(card["receiver"], t(lang, "claim_author", who=who, t=esc(card["title"]), p=card["price"],
                                                   d=await setting("claim_hours")), reply_markup=kb)
    except Exception:
        log.exception("could not send the claim to the author")


def dispute_caption(card):
    return (f"⚖️ Спір #{card['id']} · {card['price']} {COIN}\nЗаявник: <code>{card['giver']}</code>\nАвтор: <code>{card['receiver']}</code>\n"
            f"Анкета #{card['lid']} «{esc(card['title'])}»\nПричина автора: {esc(card['reason'] or '—')}\n"
            f"Докази заявника — вище.")


def dispute_kb(card):
    return KB(inline_keyboard=[
        [B(text="✅ Зарахувати", callback_data=f"dv:{card['id']}:ok"),
         B(text="❌ Фейк", callback_data=f"dv:{card['id']}:fake")],
        [B(text="✉️ Заявнику", callback_data=f"chw:{card['giver']}"),
         B(text="✉️ Автору", callback_data=f"chw:{card['receiver']}")],
        [B(text="👤 Заявник", callback_data=f"uc:{card['giver']}"),
         B(text="👤 Автор", callback_data=f"uc:{card['receiver']}")]])


async def notify_admins_dispute(bot, cid):
    card = await claim_card(cid)
    for a in ADMIN_IDS:
        try:
            await bot.send_photo(a, card["proof"], caption=dispute_caption(card), reply_markup=dispute_kb(card))
        except Exception:
            log.exception("could not send the dispute to admin")


async def claims_expiry(bot):
    """Reminds the author two hours before the deadline, auto-counts unanswered claims,
    closes disputes nobody decided within 7 days (the reserve goes back to the author). Runs hourly."""
    try:
        # Only old code can leave a verified claim pending after committing. Release its reserve
        # and let the user retry the Telegram check. Allow time for the old instance to finish on deploy.
        expired = await db.fetch("""update claims set status='expired', decided=now()
            where status='pending' and verified and created < now() - interval '5 minutes' returning receiver""")
        for uid in {row["receiver"] for row in expired}:
            await refresh_owner(uid, bot)
        hours = await num("claim_hours")
        if hours > 2:
            for x in await db.fetch("""select c.id, c.receiver, c.price, l.title from claims c join listings l on l.id=c.listing_id
                    where c.status='pending' and not c.verified and not c.reminded
                      and c.created < now() - make_interval(hours => $1)""", hours - 2):
                await db.execute("update claims set reminded=true where id=$1", x["id"])
                await notify(bot, x["receiver"], "remind", claim_id=x["id"], t=esc(x["title"]), p=x["price"])
        for x in await db.fetch("""select c.id from claims c where c.status='pending' and not c.verified
                and c.created < now() - make_interval(hours => $1)
                and not exists (select 1 from fsm f where f.state=$2 and f.data->>'cid' = c.id::text
                                and f.updated > now() - interval '30 minutes')""", hours, Reason.text.state):
            await apply_confirmed(bot, x["id"], auto=True)
        for x in await db.fetch("""update claims c set status='expired', decided=now()
                where status='disputed' and disputed_at < now() - interval '7 days'
                returning c.id, c.giver, c.receiver, (select title from listings where id=c.listing_id) title"""):
            for uid in (x["giver"], x["receiver"]):
                await notify(bot, uid, "claim_expired", claim_id=x["id"], t=esc(x["title"] or "—"))
            await refresh_owner(x["receiver"], bot)
    except Exception:
        log.exception("claims expiry failed")


# ---------- SUBSCRIPTION CHECK (bot is an admin of the channel) ----------
def listing_link_key_sql(value):
    return rf"regexp_replace(lower(rtrim({value}, '/')), '^https?://(www\.)?', '')"


LINK_KEY_SQL = listing_link_key_sql("link")
INPUT_LINK_KEY_SQL = listing_link_key_sql("$1::text")
_TME_HOSTS = ("t.me", "telegram.me", "telegram.dog", "www.t.me")
_NOT_USERNAME = {"joinchat", "c", "s", "addstickers", "addemoji", "addtheme", "share", "proxy", "socks", "iv", "login",
                 "boost", "setlanguage", "bg", "invoice", "confirmphone"}
WATCH_EVERY = 1800  # the watch loop runs every 30 minutes


class _Repeat(Exception):
    pass


async def ensure_unique_listing_link(con, link, excluding=None):
    """Serialize new or changed links without discarding any historical duplicates."""
    await con.execute(f"select pg_advisory_xact_lock(hashtextextended({INPUT_LINK_KEY_SQL}, 32761))", link)
    if await con.fetchval(f"""select exists(select 1 from listings where {LINK_KEY_SQL}={INPUT_LINK_KEY_SQL}
            and status<>'deleted' and ($2::int is null or id<>$2))""", link, excluding):
        raise _DuplicateLink()


def channel_ref(link):
    """Username of a public channel/group from a link, or None. Private invite links (t.me/+..., joinchat) can't be resolved."""
    p = urlparse(link)
    name = None
    if p.scheme in ("http", "https") and p.netloc in _TME_HOSTS:
        parts = [x for x in p.path.split("/") if x]
        if parts and not parts[0].startswith("+") and parts[0].lower() not in _NOT_USERNAME:
            name = parts[0]
    elif p.scheme == "tg" and p.netloc.lower() == "resolve":
        name = dict(parse_qsl(p.query)).get("domain")
    if name and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
        return name
    return None


async def bot_is_admin(bot, chan_id):
    """True/False, or None when Telegram could not answer (network, flood limit)."""
    try:
        me = await bot.me()
        m = await bot.get_chat_member(chan_id, me.id)
        return m.status == "administrator"
    except (TelegramBadRequest, TelegramForbiddenError):
        return False
    except Exception:
        return None


async def probe_channel(bot, link):
    """(chat id, bot is admin) for a link to a public channel or supergroup, otherwise (None, False)."""
    name = channel_ref(link)
    if not name:
        return None, False
    try:
        chat = await bot.get_chat("@" + name)
    except Exception as e:
        log.info("channel probe for %s failed: %s", name, e)
        return None, False
    if chat.type not in ("channel", "supergroup"):
        return None, False
    return chat.id, (await bot_is_admin(bot, chat.id)) is True


async def chan_status(bot, chan_id, uid):
    """'in', 'left' or 'kicked' for a user. Raises when Telegram refuses."""
    m = await bot.get_chat_member(chan_id, uid)
    if m.status in ("creator", "administrator", "member"):
        return "in"
    if m.status == "restricted":
        return "in" if getattr(m, "is_member", True) else "left"
    return "kicked" if m.status == "kicked" else "left"


async def disable_check(bot, chan_id):
    """The bot lost its rights in the channel: stop the automatic check, close the watch, tell the authors.
    Their listings keep working with screenshots."""
    rows = await db.fetch("update listings set chan_check=false where chan_id=$1 and chan_check returning id, owner, title", chan_id)
    await db.execute("update claims set watch_done=true where chan_id=$1 and verified and not watch_done", chan_id)
    for x in rows:
        await notify(bot, x["owner"], "n_chan_lost", t=esc(x["title"]))


async def check_member(bot, chan_id, uid):
    """'in' / 'left' / 'kicked', 'lost' (the bot is no longer an admin: the check is switched off) or 'error' (try later)."""
    try:
        return await chan_status(bot, chan_id, uid)
    except TelegramRetryAfter as e:
        await asyncio.sleep(min(e.retry_after, 30))
        return "error"
    except (TelegramBadRequest, TelegramForbiddenError):
        if await bot_is_admin(bot, chan_id) is False:
            await disable_check(bot, chan_id)
            return "lost"
        return "error"
    except Exception as e:
        log.warning("subscription check failed: %s", e)
        return "error"


async def pay_invite(bot, uid):
    """Friend bonus once the friend's tasks stopped being watched (the claim that finished the watch may be the last one)."""
    bonus, need = await num("invite_bonus"), max(1, await num("invite_tasks"))
    if bonus <= 0:
        return
    async with db.acquire() as con:
        async with con.transaction():
            inviter = await invite_due(con, uid, need)
            if not (inviter and await con.fetchval(
                    "update users set invite_paid=true where id=$1 and not invite_paid returning id", uid)):
                return
            await add_coins(con, inviter, bonus, "invite")
    await notify(bot, inviter, "n_invite", cat="coins", n=bonus)
    await refresh_owner(inviter, bot)


async def unsub_reverse(bot, cid):
    """The executor left the channel during the watch: take the reward back, charge the penalty, give the payment back to the author.
    Guarded by status and watch_done, so it happens once."""
    pen, lim = await num("unsub_penalty"), await num("unsub_limit")
    async with db.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("""update claims set status='unsub', decided=now(), watch_done=true
                where id=$1 and status='confirmed' and verified and not watch_done
                returning giver, receiver, price, reward, listing_id""", cid)
            if not row:
                return False
            title = await con.fetchval("select title from listings where id=$1", row["listing_id"]) or "—"
            reward = row["reward"] if row["reward"] is not None else row["price"]
            await add_coins(con, row["giver"], -reward, "unsub", cid)
            if pen:
                await add_coins(con, row["giver"], -pen, "unsub_fine", cid)
            await add_coins(con, row["receiver"], row["price"], "unsub_refund", cid)
            n = await con.fetchval("update users set rating=greatest(rating-1, 0), unsubs=unsubs+1 where id=$1 returning unsubs",
                                   row["giver"])
    lang = await user_lang(row["giver"])
    extra = t(lang, "n_unsub_block", n=lim) if lim and n >= lim else ""
    await notify(bot, row["giver"], "n_unsub", claim_id=cid, t=esc(title), r=reward, p=pen, f=await free_coins(row["giver"]), x=extra)
    await notify(bot, row["receiver"], "n_unsub_refund", cat="coins", claim_id=cid, t=esc(title), n=row["price"],
                 f=await free_coins(row["receiver"]))
    await refresh_owner(row["giver"], bot)
    await refresh_owner(row["receiver"], bot)
    return True


async def watch_subscriptions(bot):
    """Checks executors of verified subscription tasks until their watch ends.
    left -> reverse the payment; kicked by the channel admins -> no penalty, the watch just ends; still in after watch_days -> done."""
    rows = await db.fetch("""select id, giver, chan_id, watch_until from claims
        where status='confirmed' and verified and not watch_done and chan_id is not null
          and (watch_checked is null or watch_checked < now() - interval '25 minutes' or watch_until <= now())
        order by watch_checked nulls first limit 200""")
    lost = set()
    for x in rows:
        if x["chan_id"] in lost:
            continue
        st = await check_member(bot, x["chan_id"], x["giver"])
        if st == "lost":
            lost.add(x["chan_id"])
        elif st == "in":
            if x["watch_until"] <= datetime.now(timezone.utc):
                if await db.fetchval("update claims set watch_done=true where id=$1 and status='confirmed' and not watch_done returning id", x["id"]):
                    await pay_invite(bot, x["giver"])
            else:
                await db.execute("update claims set watch_checked=now() where id=$1", x["id"])
        elif st == "kicked":
            if await db.fetchval("update claims set watch_done=true where id=$1 and status='confirmed' and not watch_done returning id", x["id"]):
                await pay_invite(bot, x["giver"])
        elif st == "left":
            await unsub_reverse(bot, x["id"])
        await asyncio.sleep(0.05)


async def watch_loop(bot):
    while True:
        try:
            await watch_subscriptions(bot)
        except Exception:
            log.exception("subscription watch failed")
        await asyncio.sleep(WATCH_EVERY)


async def sub_note(lang, key):
    """Rules/coins text about the subscription watch (empty when the watch is turned off)."""
    d = await num("watch_days")
    if d <= 0:
        return ""
    return t(lang, key, d=d, p=await num("unsub_penalty"), l=await num("unsub_limit"))


async def require_claim_listing(con, listing, *, verified):
    # Hold a shared row lock until the claim is committed so pause or link edits cannot pass it.
    if not await con.fetchval("""select id from listings where id=$1 and owner=$2 and price=$3 and link=$4
            and chan_id is not distinct from $5 and chan_check=$6 and status='active' and not owner_paused
            and ($7::int is null or proof_mode=$7)
            for share""", listing["id"], listing["owner"], listing["price"], listing["link"], listing["chan_id"], verified,
                              listing.get("proof_mode")):
        raise _ListingUnavailable()


async def pay_verified_subscription(uid, listing, fee, bonus, need, watch_days):
    """Create a verified claim, pay it and start the watch, or roll back all three."""
    owner, lid, price = listing["owner"], listing["id"], listing["price"]
    limits = await pair_task_limits()
    async with db.acquire() as con:
        async with con.transaction():
            # Serialize checks and charges for the same author, even when clicks arrive together.
            await con.fetch("select id from users where id in ($1,$2) order by id for update", uid, owner)
            await require_claim_listing(con, listing, verified=True)
            if await free_coins(owner, con) < price:
                raise _NoCoins()
            if await con.fetchval("select exists(select 1 from claims where giver=$1 and listing_id=$2 and status <> 'expired')",
                                  uid, lid):
                raise _Repeat()
            await ensure_pair_task_slot(con, uid, owner, *limits)
            cid = await con.fetchval(
                """insert into claims(listing_id, giver, receiver, proof, price, verified, chan_id)
                   values($1,$2,$3,'subscription',$4,true,$5) returning id""", lid, uid, owner, price, listing["chan_id"])
            payment = await confirm_claim_in_transaction(con, cid, fee, bonus, need, watch_days=watch_days)
            if payment is None:
                raise RuntimeError("new verified claim could not be confirmed")
    return payment


async def subscription_retry(c, lang, listing, origin, message):
    rows = [[B(text=t(lang, "open_channel"), url=listing["link"])],
            [B(text=t(lang, "check_again"), callback_data=claim_action(listing["id"], origin))],
            [catalog_back(lang, origin)]]
    await screen(c, "sub", t(lang, message), KB(inline_keyboard=rows))
    await c.answer()


async def claim_by_subscription(c: CallbackQuery, lang, x, origin=None):
    """Listing with a channel where the bot is an admin: the bot checks the subscription itself and pays at once."""
    uid = c.from_user.id
    st = await check_member(c.bot, x["chan_id"], uid)
    if st == "lost":
        return await subscription_retry(c, lang, x, origin, "chan_off_now")
    if st == "error":
        return await subscription_retry(c, lang, x, origin, "chan_err")
    if st != "in":
        return await subscription_retry(c, lang, x, origin, "chan_not_sub")
    try:
        fee, bonus, need = await payment_settings()
        wd = await num("watch_days")
        payment = await pay_verified_subscription(uid, x, fee, bonus, need, wd)
    except asyncpg.UniqueViolationError:
        return await c.answer(t(lang, "claim_pair"), show_alert=True)
    except _NoCoins:
        return await c.answer(t(lang, "claim_nocoins"), show_alert=True)
    except _Repeat:
        return await c.answer(t(lang, "claim_repeat"), show_alert=True)
    except _PairTaskLimit as e:
        return await c.answer(pair_limit_text(lang, *e.args), show_alert=True)
    except _ListingUnavailable:
        return await c.answer(t(lang, "claim_gone"), show_alert=True)
    except Exception:
        log.exception("paying a verified claim failed")
        return await subscription_retry(c, lang, x, origin, "chan_err")
    try:
        w = t(lang, "sub_watch", d=wd, p=await num("unsub_penalty")) if wd > 0 else ""
        rows = claim_open_kb(lang, payment[-1], origin).inline_keyboard + home_kb().inline_keyboard
        await screen(c, "saved", t(lang, "sub_paid", n=payment[3], w=w), KB(inline_keyboard=rows))
        await c.answer()
    finally:
        try:
            await notify_confirmed(c.bot, payment, bonus, verified=True)
        except Exception:
            log.exception("verified claim was paid, but post-payment notifications failed")


async def alog(aid, kind, target=None, note=None):
    """Admin journal: who changed what."""
    try:
        await db.execute("insert into admin_log(admin_id, kind, target, note) values($1,$2,$3,$4)", aid, kind,
                         None if target is None else str(target), (note or "")[:300] or None)
    except Exception:
        log.exception("admin journal write failed")


async def rules_caption(lang):
    return t(lang, "rules_text", hours=await setting("claim_hours"), pen=await setting("penalty_per_strike"),
             sub=await sub_note(lang, "rules_sub"))


async def rating_text(uid, lang):
    u = await db.fetchrow("select coins, rating, fakes, free_coins(id) f from users where id=$1", uid)
    s = await owner_stats(uid)
    pct = t(lang, "pct_fmt", p=s["pct"], n=s["total"]) if s["total"] else t(lang, "pct_none")
    return t(lang, "rt_main", c=u["coins"], f=u["f"], r=u["rating"], p=pct, fk=u["fakes"])


def rating_kb(lang):
    return KB(inline_keyboard=[
        [B(text=t(lang, "b_what"), callback_data="rt:what"), B(text=t(lang, "b_top"), callback_data="rt:top")],
        [B(text=t(lang, "b_tasks"), callback_data="tasks"), B(text=t(lang, "b_rules"), callback_data="rules:view")],
        [B(text=t(lang, "b_coins"), callback_data="coins"), B(text=t(lang, "b_invite"), callback_data="inv")],
        [B(text="🏠", callback_data="menu")]])


def rules_kb(lang, accept=True):
    rows = [[B(text=t(lang, "b_accept"), callback_data="rules:ok")]] if accept else []
    rows.append([B(text="🏠", callback_data="menu")])
    return KB(inline_keyboard=rows)


def sub_kb(lang, back="rt"):
    return KB(inline_keyboard=[[B(text=t(lang, "b_back"), callback_data=back)], [B(text="🏠", callback_data="menu")]])


# ---------- KEYBOARDS ----------
def lang_kb():
    return KB(inline_keyboard=[[B(text="🇷🇺 Русский", callback_data="sl:ru"),
                                B(text="🇺🇦 Українська", callback_data="sl:uk"),
                                B(text="🇬🇧 English", callback_data="sl:en")]])


def menu_kb(lang, is_admin=False, *, resume_draft=False):
    def b(k, cb):
        return B(text=t(lang, k), callback_data=cb)
    rows = [[b("b_cat", "cat")], [b("resume_draft" if resume_draft else "b_new", "new"), b("b_my", "my")],
            [b("b_coins", "coins"), b("b_rating", "rt")],
            [b("b_notif", "nt"), b("b_lang", "lang")], [b("b_support", "sup")]]
    if is_admin:
        rows.append([b("b_admin", "adm")])
    return KB(inline_keyboard=rows)


# ---------- ILLUSTRATIONS ----------
ROOT_DIR = Path(__file__).parent
IMG_DIRS = [ROOT_DIR / "img", ROOT_DIR]  # img/ first; images next to main.py keep working
_file_ids = {}
_callback_timing = ContextVar("callback_timing", default=None)


def find_img(name):
    for d in IMG_DIRS:
        p = d / f"{name}.png"
        if p.exists():
            return p
    return None


async def send_screen(bot, chat_id, name, text, kb=None):
    """Sends a message with an illustration on top (<name>.png). Falls back to plain text."""
    path = find_img(name)
    if path and len(text) <= 1024:
        fid = _file_ids.get(name)
        try:
            msg = await bot.send_photo(chat_id, fid or FSInputFile(path), caption=text, reply_markup=kb)
            if not fid:
                _file_ids[name] = msg.photo[-1].file_id
            return msg
        except TelegramForbiddenError:
            raise
        except Exception:
            log.exception("send_photo failed, falling back to text")
    return await bot.send_message(chat_id, text, reply_markup=kb)


async def screen(event, name, text, kb=None):
    timing = _callback_timing.get() if isinstance(event, CallbackQuery) else None
    started = time.monotonic()
    if timing is not None:
        timing.setdefault("before_screen_ms", round(1000 * (started - timing["started"])))
    try:
        return await _render_screen(event, name, text, kb)
    finally:
        if timing is not None:
            timing["screen_ms"] = timing.get("screen_ms", 0) + round(1000 * (time.monotonic() - started))


async def _render_screen(event, name, text, kb=None):
    """Updates the bot's current message in place: one API call, nothing deleted.
    If a photo caption would be too long, send the screen as a new text message."""
    if not isinstance(event, CallbackQuery):
        return await send_screen(event.bot, event.chat.id, name, text, kb)
    msg = event.message
    path = find_img(name)
    fits = len(text) <= 1024
    try:
        if path and fits and (msg.photo or msg.text is not None):
            fid = _file_ids.get(name)
            if msg.photo and fid == msg.photo[-1].file_id:
                return await msg.edit_caption(caption=text, reply_markup=kb)
            res = await msg.edit_media(InputMediaPhoto(media=fid or FSInputFile(path), caption=text), reply_markup=kb)
            if not fid and res is not True:
                _file_ids[name] = res.photo[-1].file_id
            return res
        if not path and fits and msg.photo:
            return await msg.edit_caption(caption=text, reply_markup=kb)
        if not path and not msg.photo:
            return await msg.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            return msg
        log.warning("in-place edit failed, sending new message: %s", e)
    res = await send_screen(event.bot, msg.chat.id, name, text, kb)
    try:
        await msg.delete()
    except Exception:
        pass
    return res


def home_kb():
    return KB(inline_keyboard=[[B(text="🏠", callback_data="menu")]])


# ---------- MIDDLEWARE ----------
_seen = {}  # uid -> (lang, banned, monotonic time of the last DB write, username)
SEEN_TTL = 300  # last_seen is written at most once per 5 minutes per user


class CallbackTiming(BaseMiddleware):
    async def __call__(self, handler, event, data):
        timing = {"started": time.monotonic()}
        token = _callback_timing.set(timing)
        try:
            return await handler(event, data)
        finally:
            _callback_timing.reset(token)
            elapsed = round(1000 * (time.monotonic() - timing["started"]))
            if elapsed >= 500:
                action = (event.data or "").partition(":")[0]
                if not re.fullmatch(r"[a-z]{1,16}", action):
                    action = "other"
                log.info("slow callback action=%s total_ms=%s before_screen_ms=%s screen_ms=%s",
                         action, elapsed, timing.get("before_screen_ms", "-"), timing.get("screen_ms", "-"))


class NavigationFeedback(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if not get_flag(data, "navigation_feedback"):
            return await handler(event, data)
        ack = asyncio.ensure_future(event.answer())
        try:
            return await handler(event, data)
        finally:
            try:
                await ack
            except TelegramAPIError:
                log.debug("navigation callback could not be acknowledged", exc_info=True)


class Mw(BaseMiddleware):
    async def __call__(self, handler, event, data):
        u = event.from_user
        if u is None:
            return await handler(event, data)
        now = time.monotonic()
        start_bonus = 0
        c = _seen.get(u.id)
        if c is None or now - c[2] > SEEN_TTL or c[3] != u.username:
            guess = (u.language_code or "")[:2]
            guess = guess if guess in LANGS else None
            ref = None
            if isinstance(event, Message) and (event.text or "").startswith("/start ref_"):
                tail = event.text.split("ref_", 1)[1].strip()
                ref = int(tail) if tail.isdigit() and int(tail) != u.id else None
            row = await db.fetchrow(
                """insert into users(id,lang,username,last_seen,invited_by)
                   values($1,$2,$3,now(),(select id from users where id=$4 and not banned))
                   on conflict(id) do update set username=excluded.username, last_seen=now()
                   returning lang, banned, (xmax = 0) inserted""",
                u.id, guess, u.username, ref)
            if row["inserted"]:
                start = await num("start_coins")
                if start > 0:
                    async with db.acquire() as con:
                        async with con.transaction():
                            await add_coins(con, u.id, start, "start")
                    # with a known language, tell about the bonus right after the welcome screen;
                    # otherwise lang_set does it once the language is chosen
                    start_bonus = start if row["lang"] else 0
            c = (row["lang"], row["banned"], now, u.username)
            _seen[u.id] = c
        is_cb = isinstance(event, CallbackQuery)
        if c[1]:
            if is_cb:  # answer silently, so the button does not keep spinning
                try:
                    await event.answer()
                except Exception:
                    pass
            return
        msg = event.message if is_cb else event
        if c[0] is None and not (is_cb and (event.data or "").startswith("sl:")):
            await send_screen(data["bot"], msg.chat.id, "lang", t("ru", "choose"), lang_kb())
            if is_cb:
                await event.answer()
            return
        data["lang"] = c[0] or "ru"
        result = await handler(event, data)
        if start_bonus:
            await notify(data["bot"], u.id, "n_start", n=start_bonus)
        return result


def prune_caches():
    """Hourly: forget users idle for an hour. Their next update simply reloads them from the database."""
    edge = time.monotonic() - 3600
    for uid in [uid for uid, c in _seen.items() if c[2] < edge]:
        _seen.pop(uid, None)
    storage.prune()


def seen_set(uid, lang=None, banned=None):
    """Keeps the middleware cache in sync after a language change or (un)ban."""
    c = _seen.get(uid)
    if c:
        _seen[uid] = (lang if lang is not None else c[0], banned if banned is not None else c[1], c[2], c[3])


# ---------- STATES ----------
class New(StatesGroup):
    title = State()
    desc = State()
    link = State()
    preview = State()
    preview_edit = State()


class OwnListing(StatesGroup):
    edit = State()


class Adm(StatesGroup):
    val = State()
    bc = State()
    chat = State()
    find = State()
    coins = State()
    lfind = State()
    ledit = State()


class Claim(StatesGroup):
    before = State()
    after = State()
    proof = State()
    review = State()
    replace = State()


class Reason(StatesGroup):
    text = State()


class Support(StatesGroup):
    write = State()


# ---------- USER ROUTER ----------
r = Router()
r.callback_query.middleware(NavigationFeedback())


async def send_menu(target, lang, text=None, img="welcome", *, resume_draft=False):
    uid = target.from_user.id
    body = t(lang, "menu", f=await free_coins(uid))
    if text:
        body = f"{text}\n\n{body}"
    await screen(target, img, body, menu_kb(lang, uid in ADMIN_IDS, resume_draft=resume_draft))


@r.message(CommandStart())
async def start(m, lang, state: FSMContext):
    await state.clear()
    w = await setting("welcome_" + lang)
    await send_menu(m, lang, w or t(lang, "welcome"))


@r.message(Command("cancel"))
async def cancel(m, lang, state: FSMContext):
    await storage.clear(state.key)
    await send_menu(m, lang)


@r.callback_query(F.data == "menu", flags={"navigation_feedback": True})
async def menu(c: CallbackQuery, lang, state: FSMContext):
    resume = await state.get_state() == New.preview.state
    if not resume:
        await storage.clear(state.key)
    await send_menu(c, lang, resume_draft=resume)


@r.callback_query(F.data == "noop")
async def noop(c: CallbackQuery):
    await c.answer()


@r.callback_query(F.data == "lang", flags={"navigation_feedback": True})
async def lang_choose(c: CallbackQuery):
    await screen(c, "lang", t("ru", "choose"), lang_kb())


@r.callback_query(F.data.startswith("sl:"))
async def lang_set(c: CallbackQuery):
    lang, uid = c.data[3:], c.from_user.id
    if lang in LANGS:
        first = await db.fetchval("select lang is null from users where id=$1", uid)
        await db.execute("update users set lang=$2 where id=$1", uid, lang)
        seen_set(uid, lang=lang)
        await send_menu(c, lang)
        if first:
            bonus = await db.fetchval("select delta from coin_tx where uid=$1 and kind='start' order by id limit 1", uid)
            if bonus:
                await notify(c.bot, uid, "n_start", n=bonus)
    await c.answer()


# --- create listing (needs at least one free coin) ---
def no_coins_kb(lang):
    return KB(inline_keyboard=[[B(text=t(lang, "find_task"), callback_data="cat")],
                               [B(text=t(lang, "b_coins"), callback_data="coins"), B(text="🏠", callback_data="menu")]])


@r.callback_query(F.data == "new")
async def new(c: CallbackQuery, lang, state: FSMContext):
    if await state.get_state() == New.preview.state:
        await listing_preview(c, lang, await state.get_data())
        return await c.answer()
    await state.clear()
    f = await free_coins(c.from_user.id)
    if f < 1:
        await screen(c, "nocoins", t(lang, "no_coins_new", f=f), no_coins_kb(lang))
        return await c.answer()
    mx = await num("listings_max")
    if mx and await db.fetchval("select count(*) from listings where owner=$1 and status in ('active','hidden')",
                                c.from_user.id) >= mx:
        return await c.answer(t(lang, "listings_max", n=mx), show_alert=True)
    await screen(c, "new", t(lang, "new_head"), cat_kb(lang, lambda k: "nc:" + k))
    await c.answer()


@r.callback_query(F.data.regexp(r"^nc:(bot|channel|other)$"))
async def new_cat(c: CallbackQuery, lang, state: FSMContext):
    await storage.set_step(state.key, New.title, cat=c.data[3:])
    await c.message.answer(t(lang, "q_title"), reply_markup=cancel_kb(lang))
    await c.answer()


@r.message(New.title, F.text)
async def new_title(m: Message, lang, state: FSMContext):
    title = m.text.strip()[:60]
    if not title:
        return await m.answer(t(lang, "q_title"), reply_markup=cancel_kb(lang))
    await storage.set_step(state.key, New.desc, title=title)
    await m.answer(t(lang, "q_desc"), reply_markup=skip_cancel_kb(lang))


@r.message(New.desc, F.text)
async def new_desc(m: Message, lang, state: FSMContext):
    await storage.set_step(state.key, New.link, desc=m.text.strip()[:300])
    await m.answer(t(lang, "q_link"), reply_markup=cancel_kb(lang))


@r.callback_query(F.data == "nskip", StateFilter(New.desc))
async def new_desc_skip(c: CallbackQuery, lang, state: FSMContext):
    await storage.set_step(state.key, New.link, desc="")
    await c.message.answer(t(lang, "q_link"), reply_markup=cancel_kb(lang))
    await c.answer()


EDIT_PROMPTS = {"t": "ask_title", "d": "ask_desc", "l": "ask_link"}
DRAFT_FIELDS = {"t": "title", "d": "desc", "l": "draft_link"}


def edit_value(raw, field):
    value = raw.strip()
    if field == "t":
        return value[:60] or None
    if field == "d":
        return "" if value == "-" else value[:300]
    return normalize_link(value)


async def listing_preview(target, lang, draft, issue=None):
    token = draft["draft_token"]
    rows = [
        [B(text=t(lang, "b_publish"), callback_data=f"npub:{token}")],
        [B(text=t(lang, f"edit_{label}"), callback_data=f"npedit:{token}:{field}")
         for field, label in (("t", "title"), ("d", "desc"), ("l", "link")) if issue != "dup_link" or field != "l"],
        [B(text=t(lang, "b_cancel"), callback_data="cancel")],
    ]
    if issue == "dup_link":
        rows.insert(0, [B(text=t(lang, "edit_link_now"), callback_data=f"npedit:{token}:l")])
    elif issue == "draft_no_coins":
        rows.insert(0, [B(text=t(lang, "find_task"), callback_data="cat")])
    desc = f"\n{esc(draft['desc'])}" if draft.get("desc") else ""
    text = (f"<b>{t(lang, 'draft_head')}</b>\n{t(lang, 'c_' + draft['cat'])}\n"
            f"<b>{esc(draft['title'])}</b>{desc}\n🔗 {esc(draft['draft_link'])}\n\n{t(lang, 'draft_price', p=1)}")
    if issue:
        text += f"\n\n⚠️ {t(lang, issue)}"
    await screen(target, "new", text, KB(inline_keyboard=rows))


async def update_listing_preview(target, lang, state, **fields):
    await storage.set_step(state.key, New.preview, draft_token=os.urandom(6).hex(), **fields)
    await listing_preview(target, lang, await state.get_data())


@r.message(New.link, F.text)
async def new_link(m: Message, lang, state: FSMContext):
    link = normalize_link(m.text)
    if not link:
        return await m.answer(t(lang, "bad"), reply_markup=cancel_kb(lang))
    d = await state.get_data()
    if d.get("cat") not in ("bot", "channel", "other") or not d.get("title"):
        await storage.clear(state.key)
        return await send_menu(m, lang)
    await update_listing_preview(m, lang, state, draft_link=link)


@r.callback_query(New.preview, F.data.regexp(r"^npedit:[a-f0-9]{12}:[tdl]$"))
async def new_preview_edit(c: CallbackQuery, lang, state: FSMContext):
    _, token, field = c.data.split(":")
    d = await state.get_data()
    if d.get("draft_token") != token:
        return await c.answer(t(lang, "draft_old"), show_alert=True)
    await storage.set_step(state.key, New.preview_edit, draft_field=field)
    kb = KB(inline_keyboard=[
        [B(text=t(lang, "b_back"), callback_data=f"npback:{token}")],
        [B(text=t(lang, "b_cancel"), callback_data="cancel")],
    ])
    await screen(c, "new", t(lang, EDIT_PROMPTS[field]), kb)
    await c.answer()


@r.callback_query(New.preview_edit, F.data.regexp(r"^npback:[a-f0-9]{12}$"))
async def new_preview_back(c: CallbackQuery, lang, state: FSMContext):
    d = await state.get_data()
    if d.get("draft_token") != c.data.split(":")[1]:
        return await c.answer(t(lang, "draft_old"), show_alert=True)
    await update_listing_preview(c, lang, state)
    await c.answer()


@r.message(New.preview_edit, F.text)
async def new_preview_save(m: Message, lang, state: FSMContext):
    field = (await state.get_data()).get("draft_field")
    if field not in EDIT_PROMPTS:
        await storage.clear(state.key)
        return await send_menu(m, lang)
    value = edit_value(m.text, field)
    if value is None:
        return await m.answer(t(lang, EDIT_PROMPTS[field]))
    await update_listing_preview(m, lang, state, **{DRAFT_FIELDS[field]: value})


async def publish_listing(uid, draft, max_listings, chan_id, chan_ok):
    async with db.acquire() as con:
        async with con.transaction():
            owner = await con.fetchrow("select banned from users where id=$1 for update", uid)
            if not owner or owner["banned"]:
                raise _ListingUnavailable()
            link = draft["draft_link"]
            await ensure_unique_listing_link(con, link)
            if max_listings and await con.fetchval(
                    "select count(*) from listings where owner=$1 and status<>'deleted'", uid) >= max_listings:
                raise _ListingLimit()
            f = await free_coins(uid, con)
            if f < 1:
                raise _NoCoins()
            await con.execute("""insert into listings(owner,category,title,descr,link,price,chan_id,chan_check)
                values($1,$2,$3,$4,$5,1,$6,$7)""", uid, draft["cat"], draft["title"], draft.get("desc", ""), link, chan_id, chan_ok)
            await con.execute("insert into events(uid, kind) values($1, 'create')", uid)


@r.callback_query(New.preview, F.data.regexp(r"^npub:[a-f0-9]{12}$"))
async def new_publish(c: CallbackQuery, lang, state: FSMContext):
    token = c.data.split(":")[1]
    draft = await state.get_data()
    if draft.get("draft_token") != token:
        return await c.answer(t(lang, "draft_old"), show_alert=True)
    uid = c.from_user.id
    mx = await num("listings_max")
    chan_id, chan_ok = await probe_channel(c.bot, draft["draft_link"])
    if await state.get_state() != New.preview.state or (await state.get_data()).get("draft_token") != token:
        return await c.answer(t(lang, "draft_old"), show_alert=True)
    try:
        await publish_listing(uid, draft, mx, chan_id, chan_ok)
    except _DuplicateLink:
        await listing_preview(c, lang, draft, "dup_link")
        return await c.answer()
    except _ListingLimit:
        return await c.answer(t(lang, "listings_max", n=mx), show_alert=True)
    except _NoCoins:
        await listing_preview(c, lang, draft, "draft_no_coins")
        return await c.answer()
    except _ListingUnavailable:
        return await c.answer(t(lang, "listing_uneditable"), show_alert=True)
    if (await state.get_data()).get("draft_token") == token:
        await storage.clear(state.key)
    await c.answer()
    await refresh_owner(uid)
    if chan_ok:
        wd = await num("watch_days")
        text = t(lang, "saved_ver", p=1, w=t(lang, "ver_watch", d=wd) if wd > 0 else "")
    else:
        text = t(lang, "saved", p=1)
        if draft["cat"] == "channel" or chan_id:
            text += "\n\n" + t(lang, "chan_hint")
    await send_menu(c, lang, text, "saved")


@r.callback_query(F.data.regexp(r"^np(?:ub|edit|back):"))
async def old_listing_preview(c: CallbackQuery, lang):
    await c.answer(t(lang, "draft_old"), show_alert=True)


@r.message(StateFilter(New.title, New.desc, New.link, New.preview_edit))
async def new_not_text(m: Message, lang):
    await m.answer(t(lang, "need_text"), reply_markup=cancel_kb(lang))


# --- catalog ---
CAT_ORIGIN = r"(?:all|bot|channel|other):[0-9]{1,9}:[0-9]{1,10}"


def catalog_back(lang, origin):
    return B(text=t(lang, "cat_back"), callback_data=f"cb:{origin}" if origin else "cat")


def claim_action(lid, origin):
    return f"cl:{lid}:{origin.rsplit(':', 1)[0]}" if origin else f"cl:{lid}"


@r.callback_query(F.data == "cat", flags={"navigation_feedback": True})
async def cat(c: CallbackQuery, lang):
    rows = await db.fetch(f"""select viewer.rules_ok, counts.category, counts.n
        from users viewer left join lateral (
            select * from ({CAT_COUNTS_SQL}) totals where viewer.rules_ok
        ) counts on true where viewer.id=$1""", c.from_user.id)
    if not rows or not rows[0]["rules_ok"]:
        return await screen(c, "rules", await rules_caption(lang), rules_kb(lang))
    counts = {row["category"]: row["n"] for row in rows if row["category"] is not None}
    await screen(c, "catalog", t(lang, "cat_head"), cat_kb(lang, lambda k: f"p:{k}:0", counts))


async def show_page(c, lang, cat_, p, listing_id=None):
    cond, args = VISIBLE, []
    if cat_ != "all":
        args.append(cat_)
        cond += f" and l.category=${len(args)}"
    args.append(c.from_user.id)
    n_uid = len(args)
    cond += f" and not exists (select 1 from skips s where s.uid=${n_uid} and s.listing_id=l.id)"
    ulim = await num("unsub_limit")
    if ulim:
        args.append(ulim)
        cond += (f" and ((select unsubs from users where id=${n_uid}) < ${len(args)}"
                 " or (l.category <> 'channel' and l.chan_id is null))")
    args.extend((max(0, p) + 1, listing_id))
    cond += (f" and (l.id=${len(args)}::bigint or not exists (select 1 from claims cl"
             f" where cl.giver=${n_uid} and cl.listing_id=l.id and cl.status<>'expired'))")
    # Select the requested card and its totals from the same database snapshot.
    x = await db.fetchrow(
        f"""with visible as (
                select l.*, u.username, u.rating, coalesce(l.boosted_until > now(), false) boosted
                from listings l join users u on u.id=l.owner where {cond}
            ), ranked as (
                select visible.*, count(*) over () as page_total,
                       row_number() over (order by boosted desc, price desc, updated desc, id) as page_number
                from visible
            )
            select card.*, stats.ok, stats.nope,
                (select c.id from claims c where c.giver=${n_uid} and c.listing_id=card.id
                    and c.status<>'expired' order by c.id desc limit 1) submitted_id
            from ranked card
            cross join lateral (
                select count(*) filter (where status='confirmed' and disputed_at is null and not auto and not verified) ok,
                       count(*) filter (where disputed_at is not null) nope
                from claims where receiver=card.owner
            ) stats
            where card.page_number = coalesce((select page_number from ranked where id=${len(args)}::bigint),
                least(${len(args) - 1}::bigint, card.page_total))""", *args)
    if not x:
        return await screen(c, "empty", t(lang, "empty"), home_kb())
    p, n = x["page_number"] - 1, x["page_total"]
    total = x["ok"] + x["nope"]
    pct = t(lang, "pct_fmt", p=round(100 * x["ok"] / total), n=total) if total else t(lang, "pct_none")
    proof_key = "card_proof_bot" if x["chan_check"] else ("card_proof_two" if x["proof_mode"] == 2 else "card_proof_one")
    reward = calc_reward(x["price"], await num("fee_pct"))
    default_desc = "card_sub_desc" if x["chan_check"] else "card_no_desc"
    steps = [t(lang, "card_task", d=esc(x["descr"]) if x["descr"] else t(lang, default_desc)),
             t(lang, "card_proof", s=t(lang, proof_key)), t(lang, "card_pay", n=reward)]
    if x["chan_check"] and (wd := await num("watch_days")) > 0:
        steps.append(t(lang, "card_sub_watch", d=wd))
    text = f"{'🚀 ' if x['boosted'] else ''}{t(lang, 'c_' + x['category'])}\n<b>{esc(x['title'])}</b>"
    text += "\n\n" + "\n".join(steps) + "\n\n" + t(lang, "card_author_info", r=x["rating"], p=pct)
    origin = f"{cat_}:{p}:{x['id']}"
    rows = []
    if x["owner"] == c.from_user.id:
        text += f"\n\n<i>{t(lang, 'yours')}</i>"
    else:
        if x["username"]:
            url = f"https://t.me/{x['username']}"
        else:
            url = f"tg://user?id={x['owner']}"
            text += f"\n\n<i>{t(lang, 'hint')}</i>"
        rows.append([B(text=t(lang, "open_link"), url=x["link"])])
        if x["submitted_id"] is not None:
            rows.append(claim_open_kb(lang, x["submitted_id"], origin).inline_keyboard[0])
        else:
            rows.extend([[B(text=t(lang, "claim", n=reward), callback_data=claim_action(x["id"], origin))],
                         [B(text=t(lang, "skip"), callback_data=f"sk:{x['id']}:{cat_}:{p}")]])
        rows += [[B(text=t(lang, "write"), url=url), B(text=t(lang, "cat_author"), callback_data=f"ca:{origin}")],
                 [B(text=t(lang, "report"), callback_data=f"rp:{x['id']}")]]
    rows.append([B(text=t(lang, "cat_wallet"), callback_data=f"cw:{origin}")])
    nav = []
    if p > 0:
        nav.append(B(text="◀️", callback_data=f"p:{cat_}:{p - 1}"))
    nav.append(B(text=f"{p + 1}/{n}", callback_data="noop"))
    if p < n - 1:
        next_page = p if x["submitted_id"] is not None else p + 1
        nav.append(B(text="▶️", callback_data=f"p:{cat_}:{next_page}"))
    kb = KB(inline_keyboard=rows + [nav, [B(text="🏠", callback_data="menu")]])
    await screen(c, "browse", text, kb)
    await log_event(c.from_user.id, "view")


@r.callback_query(F.data.startswith("p:"), flags={"navigation_feedback": True})
async def page(c: CallbackQuery, lang):
    _, cat_, p = c.data.split(":")
    await catalog_page(c, lang, cat_, int(p))


@r.callback_query(F.data.regexp(rf"^cb:{CAT_ORIGIN}$"), flags={"navigation_feedback": True})
async def catalog_return(c: CallbackQuery, lang):
    _, cat_, p, lid = c.data.split(":")
    await catalog_page(c, lang, cat_, int(p), int(lid))


async def catalog_page(c, lang, cat_, p, lid=None):
    if p > 0:
        ch = await sub_gate(c.bot, c.from_user.id)
        if ch:
            rows = []
            if ch.startswith("@"):
                rows.append([B(text=t(lang, "b_sub"), url=f"https://t.me/{ch[1:]}")])
            back = f"cb:{cat_}:{p}:{lid}" if lid is not None else f"p:{cat_}:{p}"
            rows.append([B(text=t(lang, "check"), callback_data=back)])
            return await screen(c, "sub", t(lang, "sub", ch=esc(ch)), KB(inline_keyboard=rows))
    await show_page(c, lang, cat_, p, lid)


@r.callback_query(F.data.regexp(rf"^ca:{CAT_ORIGIN}$"))
async def catalog_author(c: CallbackQuery, lang):
    origin = c.data[3:]
    lid = int(origin.rsplit(":", 1)[1])
    row = await db.fetchrow(f"""select l.owner, u.username, u.rating from listings l
        join users u on u.id=l.owner where l.id=$1 and {VISIBLE}""", lid)
    if not row:
        return await c.answer(t(lang, "claim_gone"), show_alert=True)
    s = await owner_stats(row["owner"])
    pct = t(lang, "pct_fmt", p=s["pct"], n=s["total"]) if s["total"] else t(lang, "pct_none")
    who = f"@{esc(row['username'])}" if row["username"] else f"<code>{row['owner']}</code>"
    kb = KB(inline_keyboard=[[catalog_back(lang, origin)], [B(text="🏠", callback_data="menu")]])
    await screen(c, "rating", t(lang, "author_summary", who=who, r=row["rating"], p=pct), kb)
    await c.answer()


@r.callback_query(F.data.startswith("sk:"), flags={"navigation_feedback": True})
async def skip_listing(c: CallbackQuery, lang):
    _, lid, cat_, p = c.data.split(":")
    await db.execute("insert into skips(uid, listing_id) select $1, id from listings where id=$2 on conflict do nothing",
                     c.from_user.id, int(lid))
    await show_page(c, lang, cat_, int(p))


@r.callback_query(F.data.startswith("rp:"))
async def report(c: CallbackQuery, lang):
    lid = int(c.data[3:])
    owner = await db.fetchval("select owner from listings where id=$1 and status<>'deleted'", lid)
    if owner is None:
        return await c.answer(t(lang, "claim_gone"), show_alert=True)
    if owner == c.from_user.id:
        return await c.answer(t(lang, "yours"), show_alert=True)
    await db.execute("insert into reports(listing_id,reporter) values($1,$2) on conflict do nothing", lid, c.from_user.id)
    await log_event(c.from_user.id, "report")
    # Only trusted reporters hide a listing: older than "new_days" or with at least one confirmed task.
    # Reports from fresh accounts are still stored and visible to admins.
    cnt = await db.fetchval("""select count(*) from reports rp join users u on u.id=rp.reporter
        where rp.listing_id=$1 and not u.banned and (u.rating > 0 or u.created < now() - make_interval(days => $2))""",
                            lid, await num("new_days"))
    if cnt >= await num("report_threshold"):
        hid = await db.fetchval("update listings set status='hidden' where id=$1 and status='active' returning id", lid)
        if hid:
            for a in ADMIN_IDS:
                try:
                    await c.bot.send_message(a, f"⚠️ Анкету #{lid} приховано після {cnt} скарг. /admin → Скарги")
                except Exception as e:
                    log.warning("admin %s not reachable: %s", a, e)
    await c.answer(t(lang, "thanks"), show_alert=True)


# --- my listings: one screen with paging; renew, delete, price, screenshots, boost ---
async def listing_view(x, lang, free, p=0, n=1):
    st = []
    if x["status"] == "hidden":
        st.append(t(lang, "hidden"))
    elif x["owner_paused"]:
        st.append(t(lang, "owner_paused"))
    elif free < x["price"]:
        st.append(t(lang, "paused_tag", p=x["price"]))
    if x["boosted_until"] and x["boosted_until"] > datetime.now(timezone.utc):
        st.append(t(lang, "boosted_tag", d=f"{x['boosted_until']:%d.%m %H:%M} UTC"))
    if x["chan_check"]:
        st.append(t(lang, "tag_bot"))
    status = ("\n" + " · ".join(st)) if st else ""
    shown = x["link"] if len(x["link"]) <= 60 else x["link"][:59] + "…"
    descr = f"{esc(x['descr'])}\n" if x["descr"] else ""
    text = (f"{t(lang, 'my_title')} · {p + 1}/{n}\n\n"
            f"{t(lang, 'c_' + x['category'])}{status}\n<b>{esc(x['title'])}</b>\n{descr}"
            f"🔗 <a href='{esc(x['link'])}'>{esc(shown)}</a>")
    rows = [[B(text=t(lang, "renew"), callback_data=f"lr:{x['id']}:m"), B(text=t(lang, "delete"), callback_data=f"ld:{x['id']}")],
            [B(text=t(lang, "open_link"), url=x["link"])],
            [B(text=t(lang, "b_price", n=x["price"]), callback_data=f"lp:{x['id']}")]
            + ([] if x["chan_check"] else [B(text=t(lang, "b_pm", n=x["proof_mode"]), callback_data=f"pm:{x['id']}")])]
    if x["status"] == "active":
        action = "r" if x["owner_paused"] else "p"
        rows.append([B(text=t(lang, "owner_resume" if action == "r" else "owner_pause"),
                       callback_data=f"op:{x['id']}:{action}")])
        rows.append([B(text=t(lang, f"edit_{label}"), callback_data=f"oe:{x['id']}:{field}")
                     for field, label in (("t", "title"), ("d", "desc"), ("l", "link"))])
    if not x["chan_check"] and (x["category"] == "channel" or x["chan_id"] is not None):
        rows.append([B(text=t(lang, "b_recheck"), callback_data=f"lv:{x['id']}")])
    bp = await num("boost_price")
    if bp > 0 and x["status"] == "active" and not x["owner_paused"]:
        rows.append([B(text=t(lang, "b_boost", n=bp), callback_data=f"lb:{x['id']}")])
    if n > 1:
        nav = []
        if p > 0:
            nav.append(B(text="◀️", callback_data=f"my:{p - 1}"))
        nav.append(B(text=f"{p + 1}/{n}", callback_data="noop"))
        if p < n - 1:
            nav.append(B(text="▶️", callback_data=f"my:{p + 1}"))
        rows.append(nav)
    rows.append([B(text=t(lang, "b_new"), callback_data="new"), B(text="🏠", callback_data="menu")])
    return text, KB(inline_keyboard=rows)


async def my_rows(uid):
    return await db.fetch("""select l.*, (select coalesce(free_coins($1), 0)) free
        from listings l where owner=$1 and status<>'deleted' order by id desc""", uid)


async def show_my(c, lang, p=0, lid=None, notice=None):
    """Shows one of the user's listings in the current message. lid keeps the same listing on screen after a change."""
    uid = c.from_user.id
    rows = await my_rows(uid)
    if not rows:
        kb = KB(inline_keyboard=[[B(text=t(lang, "b_new"), callback_data="new"), B(text="🏠", callback_data="menu")]])
        return await screen(c, "empty", t(lang, "empty"), kb)
    if lid is not None:
        p = next((i for i, x in enumerate(rows) if x["id"] == lid), p)
    p = max(0, min(p, len(rows) - 1))
    text, kb = await listing_view(rows[p], lang, rows[p]["free"], p, len(rows))
    if notice:
        text = f"{notice}\n\n{text}"
    await screen(c, "my", text, kb)


async def refresh_listing_msg(c, lid, lang):
    await show_my(c, lang, lid=lid)


@r.callback_query(F.data == "my", flags={"navigation_feedback": True})
async def my(c: CallbackQuery, lang):
    await show_my(c, lang)


@r.callback_query(F.data.regexp(r"^my:\d+$"), flags={"navigation_feedback": True})
async def my_page(c: CallbackQuery, lang):
    await show_my(c, lang, int(c.data[3:]))


@r.callback_query(F.data.regexp(r"^op:\d+:[pr]$"))
async def owner_pause_listing(c: CallbackQuery, lang):
    _, lid, action = c.data.split(":")
    lid, uid = int(lid), c.from_user.id
    if not await db.fetchval("""update listings set owner_paused=$3 where id=$1 and owner=$2 and status='active'
            returning id""", lid, uid, action == "p"):
        return await c.answer(t(lang, "listing_uneditable"), show_alert=True)
    await c.answer()
    await refresh_owner(uid)
    await show_my(c, lang, lid=lid)


@r.callback_query(F.data.regexp(r"^oe:\d+:[tdl]$"))
async def owner_edit_listing(c: CallbackQuery, lang, state: FSMContext):
    _, lid, field = c.data.split(":")
    lid = int(lid)
    if not await db.fetchval("select id from listings where id=$1 and owner=$2 and status='active'", lid, c.from_user.id):
        return await c.answer(t(lang, "listing_uneditable"), show_alert=True)
    await storage.set_step(state.key, OwnListing.edit, edit_listing_id=lid, edit_field=field)
    kb = KB(inline_keyboard=[[B(text=t(lang, "mine_button"), callback_data=f"oeback:{lid}")]])
    await screen(c, "my", t(lang, EDIT_PROMPTS[field]), kb)
    await c.answer()


@r.callback_query(OwnListing.edit, F.data.regexp(r"^oeback:\d+$"))
async def owner_edit_back(c: CallbackQuery, lang, state: FSMContext):
    lid = (await state.get_data()).get("edit_listing_id")
    if lid == int(c.data.split(":")[1]):
        await storage.clear(state.key)
        await show_my(c, lang, lid=lid)
    await c.answer()


class _ListingLinkBusy(Exception):
    pass


async def change_listing_link(lid, link, chan_id, chan_ok, *, owner=None):
    async with db.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("""select link from listings where id=$1 and status<>'deleted'
                and ($2::bigint is null or (owner=$2 and status='active')) for update""", lid, owner)
            if not row:
                raise _ListingUnavailable()
            if row["link"] == link:
                return
            if await con.fetchval("select exists(select 1 from claims where listing_id=$1 and status in ('pending','disputed'))", lid):
                raise _ListingLinkBusy()
            await ensure_unique_listing_link(con, link, excluding=lid)
            await con.execute("update listings set link=$2, chan_id=$3, chan_check=$4 where id=$1", lid, link, chan_id, chan_ok)


@r.message(OwnListing.edit, F.text)
async def owner_edit_save(m: Message, lang, state: FSMContext):
    d = await state.get_data()
    lid, field = d.get("edit_listing_id"), d.get("edit_field")
    if not lid or field not in EDIT_PROMPTS:
        await storage.clear(state.key)
        return await send_menu(m, lang)
    value = edit_value(m.text, field)
    if value is None:
        return await m.answer(t(lang, EDIT_PROMPTS[field]))
    uid = m.from_user.id
    try:
        if field == "l":
            chan_id, chan_ok = await probe_channel(m.bot, value)
            await change_listing_link(lid, value, chan_id, chan_ok, owner=uid)
        else:
            column = "title" if field == "t" else "descr"
            if not await db.fetchval(f"""update listings set {column}=$3 where id=$1 and owner=$2 and status='active'
                    returning id""", lid, uid, value):
                raise _ListingUnavailable()
    except _DuplicateLink:
        return await m.answer(t(lang, "dup_link"))
    except _ListingLinkBusy:
        return await m.answer(t(lang, "listing_link_busy"))
    except _ListingUnavailable:
        await storage.clear(state.key)
        return await send_menu(m, lang, t(lang, "listing_uneditable"))
    await storage.clear(state.key)
    await show_my(m, lang, lid=lid, notice=t(lang, "listing_edited"))


@r.callback_query(F.data.startswith("lr:"))
async def renew(c: CallbackQuery, lang):
    """lr:ID comes from the expiry reminder (left as it is), lr:ID:m from the "My listings" screen (refreshed)."""
    parts = c.data.split(":")
    lid = int(parts[1])
    await db.execute("update listings set updated=now(), warned=false where id=$1 and owner=$2 and status<>'deleted'",
                     lid, c.from_user.id)
    await c.answer(t(lang, "done"), show_alert=True)
    if len(parts) > 2:
        await show_my(c, lang, lid=lid)


async def purge_deleted():
    """Removes deleted listings that never had claims. Listings with claims stay hidden as 'deleted',
    so open claims keep their reserve and the task history and coin journal stay intact."""
    await db.execute("""delete from listings l where l.status='deleted' and not exists
        (select 1 from claims c where c.listing_id=l.id)""")


@r.callback_query(F.data.startswith("ld:"))
async def delete(c: CallbackQuery, lang):
    lid, uid = int(c.data[3:]), c.from_user.id
    ids = [x["id"] for x in await my_rows(uid)]
    await db.execute("update listings set status='deleted' where id=$1 and owner=$2", lid, uid)
    await purge_deleted()
    await refresh_owner(uid)
    await c.answer(t(lang, "done"))
    await show_my(c, lang, ids.index(lid) if lid in ids else 0)


@r.callback_query(F.data.startswith("lp:"))
async def price_cycle(c: CallbackQuery, lang):
    lid, mx = int(c.data[3:]), max(1, await num("price_max"))
    n = await db.fetchval("""update listings set price = case when price >= $3 then 1 else price + 1 end
        where id=$1 and owner=$2 and status<>'deleted' returning price""", lid, c.from_user.id, mx)
    if not n:
        return await c.answer()
    await refresh_owner(c.from_user.id, c.bot)
    await refresh_listing_msg(c, lid, lang)
    await c.answer(t(lang, "price_set", n=n), show_alert=True)


@r.callback_query(F.data.startswith("pm:"))
async def proof_mode(c: CallbackQuery, lang):
    lid = int(c.data[3:])
    n = await db.fetchval(
        "update listings set proof_mode = case when proof_mode=1 then 2 else 1 end where id=$1 and owner=$2 returning proof_mode",
        lid, c.from_user.id)
    if not n:
        return await c.answer()
    await refresh_listing_msg(c, lid, lang)
    await c.answer(t(lang, "pm_set", n=n), show_alert=True)


@r.callback_query(F.data.startswith("lb:"))
async def boost(c: CallbackQuery, lang):
    lid, uid = int(c.data[3:]), c.from_user.id
    price, hours = await num("boost_price"), max(1, await num("boost_hours"))
    if price <= 0:
        return await c.answer(t(lang, "boost_off"), show_alert=True)
    async with db.acquire() as con:
        async with con.transaction():
            await con.execute("select 1 from users where id=$1 for update", uid)
            f = await free_coins(uid, con)
            ok = f >= price and await con.fetchval(
                "select id from listings where id=$1 and owner=$2 and status='active' and not owner_paused for update", lid, uid)
            if ok:
                await add_coins(con, uid, -price, "boost", listing_id=lid)
                await con.execute("""update listings set boosted_until = greatest(coalesce(boosted_until, now()), now())
                    + make_interval(hours => $2) where id=$1""", lid, hours)
    if not ok:
        return await c.answer(t(lang, "boost_no", n=price, f=f), show_alert=True)
    await refresh_owner(uid, c.bot)
    await refresh_listing_msg(c, lid, lang)
    await c.answer(t(lang, "boost_ok", h=hours, n=price), show_alert=True)


@r.callback_query(F.data.startswith("lv:"))
async def recheck_chan(c: CallbackQuery, lang):
    lid = int(c.data[3:])
    x = await db.fetchrow("select link from listings where id=$1 and owner=$2 and status<>'deleted'", lid, c.from_user.id)
    if not x:
        return await c.answer()
    chan_id, ok = await probe_channel(c.bot, x["link"])
    if not await db.fetchval("""update listings set chan_id=$2, chan_check=$3
            where id=$1 and link=$4 and status<>'deleted' returning id""", lid, chan_id, ok, x["link"]):
        return await c.answer(t(lang, "listing_uneditable"), show_alert=True)
    await refresh_listing_msg(c, lid, lang)
    await c.answer(t(lang, "recheck_ok" if ok else "recheck_no"), show_alert=True)


# --- shared inputs: cancel and skip buttons ---
def cancel_kb(lang):
    return KB(inline_keyboard=[[B(text=t(lang, "b_cancel"), callback_data="cancel")]])


def skip_cancel_kb(lang):
    return KB(inline_keyboard=[[B(text=t(lang, "b_skip"), callback_data="nskip")],
                               [B(text=t(lang, "b_cancel"), callback_data="cancel")]])


@r.callback_query(F.data == "cancel")
async def cancel_cb(c: CallbackQuery, lang, state: FSMContext):
    await storage.clear(state.key)
    await send_menu(c, lang)
    await c.answer()


def normalize_link(raw):
    """Accepts t.me/..., telegram.me/..., https://..., http://..., bare domains, @username and tg:// deep links."""
    s = (raw or "").strip()
    if not s or len(s) > 290 or re.search(r"\s", s):
        return None
    if re.fullmatch(r"@[A-Za-z0-9_]{4,32}", s):
        return f"https://t.me/{s[1:]}"
    if re.fullmatch(r"tg://(?:resolve|join)\?\S{2,250}", s, re.IGNORECASE):  # other tg:// actions (proxy, login...) are refused
        return s
    if not re.match(r"https?://", s, re.IGNORECASE):
        if not re.match(r"[\w.-]+\.[a-z]{2,}(/\S*)?$", s, re.IGNORECASE):
            return None
        s = "https://" + s
    try:
        p = urlparse(s)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or "." not in p.netloc:
        return None
    return urlunparse(p._replace(scheme=p.scheme.lower(), netloc=p.netloc.lower()))


# --- my tasks: claim history and deadlines ---
TASKS_PER_PAGE = 6


def task_status_key(claim):
    status = claim["status"]
    if status == "pending":
        return "task_retry" if claim["verified"] else "tk_pending"
    if status == "confirmed" and claim["verified"] and not claim["watch_done"]:
        return "task_watching"
    return {"disputed": "task_disputed", "confirmed": "tk_done", "unsub": "tk_unsub",
            "expired": "task_expired"}.get(status, "tk_rejected")


def task_date(ts):
    return ts.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")


@r.callback_query(F.data.regexp(r"^tasks(?::[0-9]{1,7})?$"), flags={"navigation_feedback": True})
async def tasks_view(c: CallbackQuery, lang):
    p = int(c.data.partition(":")[2] or "0")
    rows = await db.fetch("""select c.id, coalesce(l.title, '—') title
        from claims c left join listings l on l.id=c.listing_id where c.giver=$1
        order by c.created desc, c.id desc offset $2 limit $3""", c.from_user.id, p * TASKS_PER_PAGE, TASKS_PER_PAGE + 1)
    buttons = [[B(text=f"{row['title'][:35]} · {t(lang, 'task_id', n=row['id'])}",
                  callback_data=f"td:{row['id']}:{p}")] for row in rows[:TASKS_PER_PAGE]]
    nav = []
    if p:
        nav.append(B(text="◀️", callback_data=f"tasks:{p - 1}" if rows else "tasks"))
    if len(rows) > TASKS_PER_PAGE:
        nav.append(B(text="▶️", callback_data=f"tasks:{p + 1}"))
    if nav:
        buttons.append(nav)
    buttons += sub_kb(lang).inline_keyboard
    text = t(lang, "tasks_head") + ("\n\n" + t(lang, "tk_empty") if not rows else "")
    await screen(c, "tasks", text, KB(inline_keyboard=buttons))


@r.callback_query(F.data.regexp(r"^td:[0-9]{1,19}:[0-9]{1,7}$"))
async def task_detail(c: CallbackQuery, lang):
    _, cid, p = c.data.split(":")
    await show_claim_details(c, lang, int(cid), f"tasks:{p}", role="giver")


@r.callback_query(F.data.regexp(rf"^tc:[0-9]{{1,19}}(?::{CAT_ORIGIN})?$"))
async def open_claim(c: CallbackQuery, lang):
    _, cid, *origin = c.data.split(":", 2)
    await show_claim_details(c, lang, int(cid), f"cb:{origin[0]}" if origin else None)


async def show_claim_details(c, lang, cid, back=None, *, role=None):
    uid = c.from_user.id
    if cid > 2**63 - 1:
        return await c.answer(t(lang, "task_missing"), show_alert=True)
    claim = await db.fetchrow("""select c.id, c.giver, c.receiver, c.status, c.created, c.price, c.reward, c.verified, c.watch_done,
            c.watch_until, c.disputed_at, c.reason, coalesce(l.title, '—') title
        from claims c left join listings l on l.id=c.listing_id
        where c.id=$1 and (($3::text is distinct from 'receiver' and c.giver=$2)
            or ($3 is distinct from 'giver' and c.receiver=$2))""", cid, uid, role)
    if not claim:
        return await c.answer(t(lang, "task_missing"), show_alert=True)
    is_author = claim["receiver"] == uid
    lines = [f"<b>{t(lang, 'task_id', n=claim['id'])} · {esc(claim['title'])}</b>",
             t(lang, task_status_key(claim)), t(lang, "task_created", date=task_date(claim["created"]))]
    if claim["status"] in ("pending", "disputed"):
        lines.append(t(lang, "task_reserved", n=claim["price"]))
    if claim["status"] == "pending" and not claim["verified"]:
        deadline = claim["created"] + timedelta(hours=await num("claim_hours"))
        lines.append(t(lang, "task_author_due", date=task_date(deadline)))
    elif claim["status"] == "disputed" and claim["disputed_at"]:
        lines.append(t(lang, "task_admin_due", date=task_date(claim["disputed_at"] + timedelta(days=7))))
    elif claim["status"] == "confirmed" and claim["verified"] and not claim["watch_done"] and claim["watch_until"]:
        lines.append(t(lang, "task_watch_due", date=task_date(claim["watch_until"])))
    elif claim["status"] == "expired" and claim["verified"]:
        lines.append(t(lang, "task_retry"))
    if claim["status"] == "confirmed" and claim["reward"] is not None:
        lines.append(t(lang, "claim_charge" if is_author else "task_paid_amount", n=claim["price"] if is_author else claim["reward"]))
    if claim["reason"]:
        lines.append(t(lang, "task_reason", reason=esc(claim["reason"])))
    back = back or ("coins" if is_author else "tasks")
    kb = sub_kb(lang, back=back)
    if is_author and claim["status"] == "pending" and not claim["verified"]:
        kb = KB(inline_keyboard=[[B(text=t(lang, "yes_btn"), callback_data=f"cf:{cid}"),
                                  B(text=t(lang, "no_btn"), callback_data=f"cd:{cid}")]] + kb.inline_keyboard)
    await screen(c, "tasks", "\n".join(lines), kb)
    await c.answer()


# --- rules and profile ---
@r.callback_query(F.data == "rules:ok")
async def rules_accept(c: CallbackQuery, lang):
    await db.execute("update users set rules_ok=true where id=$1", c.from_user.id)
    await cat(c, lang)
    await c.answer()


@r.callback_query(F.data == "rules:view")
async def rules_view(c: CallbackQuery, lang):
    await screen(c, "rules", await rules_caption(lang), sub_kb(lang))
    await c.answer()


@r.callback_query(F.data == "rt", flags={"navigation_feedback": True})
async def rating_main(c: CallbackQuery, lang):
    await screen(c, "rating", await rating_text(c.from_user.id, lang), rating_kb(lang))


@r.callback_query(F.data == "rt:what")
async def rating_what(c: CallbackQuery, lang):
    await screen(c, "rating", t(lang, "rt_what_text"), sub_kb(lang))
    await c.answer()


@r.callback_query(F.data == "rt:top")
async def rating_top(c: CallbackQuery, lang):
    rows = await db.fetch("select username, rating from users where rating>0 and not banned order by rating desc, id limit 10")
    body = "\n".join(f"{i}. {('@' + esc(x['username'])) if x['username'] else '—'} · {x['rating']}"
                     for i, x in enumerate(rows, 1))
    await screen(c, "rating", t(lang, "rt_top_title") + (body if rows else t(lang, "rt_top_empty")), sub_kb(lang))
    await c.answer()


# --- coins ---
def tx_lines(rows, lang):
    lines = []
    for x in rows:
        if x["tx_id"] is None:
            continue
        info = [tx_label(lang, x["kind"])]
        if x["claim_id"] is not None:
            info.append(t(lang, "task_id", n=x["claim_id"]))
        if x["listing_id"] is not None:
            listing = t(lang, "tx_listing_ref", n=x["listing_id"])
            if x["listing_title"]:
                title = x["listing_title"]
                listing += f" «{esc(title[:32])}{'…' if len(title) > 32 else ''}»"
            info.append(listing)
        icon = "🟢" if x["delta"] > 0 else "🔴"
        lines.append(f"{icon} {x['delta']:+d} · {x['created']:%d.%m} · " + " · ".join(info))
    return "\n".join(lines) or t(lang, "tx_none")


@r.callback_query(F.data == "coins", flags={"navigation_feedback": True})
async def coins_view(c: CallbackQuery, lang):
    await show_wallet(c, lang)


@r.callback_query(F.data.regexp(rf"^cw:{CAT_ORIGIN}$"), flags={"navigation_feedback": True})
async def catalog_wallet(c: CallbackQuery, lang):
    await show_wallet(c, lang, c.data[3:])


async def show_wallet(c, lang, origin=None):
    rows = await db.fetch("""with balance as materialized (
            select id, coins, free_coins(id) f from users where id=$1
        )
        select u.coins, u.f, tx.id tx_id, tx.delta, tx.kind, tx.created, tx.claim_id,
            coalesce(c.listing_id, tx.listing_id) listing_id, l.title listing_title
        from balance u left join lateral (
            select id, delta, kind, created, claim_id, listing_id from coin_tx where uid=u.id order by id desc limit 6
        ) tx on true
        left join claims c on c.id=tx.claim_id
        left join listings l on l.id=coalesce(c.listing_id, tx.listing_id)
        order by tx.id desc""", c.from_user.id)
    u = rows[0]
    text = t(lang, "coins_main", c=u["coins"], h=u["coins"] - u["f"], f=u["f"],
             warn=t(lang, "coins_warn") if u["f"] <= 0 else "", tx=tx_lines(rows, lang))
    rows = [[B(text=t(lang, "wallet_held"), callback_data=f"rh:0:{origin}" if origin else "rh:0")],
            [B(text=t(lang, "b_what"), callback_data="coins:how"), B(text=t(lang, "b_cat"), callback_data="cat")],
            [B(text=t(lang, "b_invite"), callback_data="inv")]]
    if origin:
        rows.append([catalog_back(lang, origin)])
    rows.append([B(text="🏠", callback_data="menu")])
    kb = KB(inline_keyboard=rows)
    await screen(c, "coins", text, kb)


@r.callback_query(F.data.regexp(rf"^rh:[0-9]{{1,7}}(?::{CAT_ORIGIN})?$"), flags={"navigation_feedback": True})
async def reserved_coins(c: CallbackQuery, lang):
    _, page, *origin = c.data.split(":", 2)
    p = int(page)
    suffix = f":{origin[0]}" if origin else ""
    rows = await db.fetch("""with held as (
            select c.id, c.price, coalesce(l.title, '—') title, sum(c.price) over () total
            from claims c left join listings l on l.id=c.listing_id
            where c.receiver=$1 and c.status in ('pending','disputed')
        ) select * from held order by id desc offset $2 limit $3""", c.from_user.id, p * TASKS_PER_PAGE, TASKS_PER_PAGE + 1)
    if not rows and p:
        kb = sub_kb(lang, back=f"rh:0{suffix}")
        return await screen(c, "coins", t(lang, "wallet_held_empty"), kb)
    buttons = [[B(text=f"{r['title'][:32]} · {r['price']} 🪙 · #{r['id']}", callback_data=f"rd:{r['id']}:{p}{suffix}")]
               for r in rows[:TASKS_PER_PAGE]]
    nav = []
    if p:
        nav.append(B(text="◀️", callback_data=f"rh:{p - 1}{suffix}"))
    if len(rows) > TASKS_PER_PAGE:
        nav.append(B(text="▶️", callback_data=f"rh:{p + 1}{suffix}"))
    if nav:
        buttons.append(nav)
    buttons.append([B(text=t(lang, "wallet_back"), callback_data=f"cw:{origin[0]}" if origin else "coins")])
    body = t(lang, "wallet_held_title", n=rows[0]["total"]) if rows else t(lang, "wallet_held_empty")
    await screen(c, "coins", body, KB(inline_keyboard=buttons))


@r.callback_query(F.data.regexp(rf"^rd:[0-9]{{1,19}}:[0-9]{{1,7}}(?::{CAT_ORIGIN})?$"))
async def reserved_claim(c: CallbackQuery, lang):
    _, cid, page_and_origin = c.data.split(":", 2)
    await show_claim_details(c, lang, int(cid), f"rh:{page_and_origin}", role="receiver")


@r.callback_query(F.data == "coins:how")
async def coins_how(c: CallbackQuery, lang):
    bp, bh, inv, fee = await num("boost_price"), await num("boost_hours"), await num("invite_bonus"), await num("fee_pct")
    text = t(lang, "coins_how", mx=max(1, await num("price_max")), pen=await setting("penalty_per_strike"),
             boost=t(lang, "how_boost", n=bp, h=bh) if bp > 0 else "",
             invite=t(lang, "how_invite", n=inv, k=max(1, await num("invite_tasks"))) if inv > 0 else "",
             fee=t(lang, "how_fee", n=fee) if fee > 0 else "", sub=await sub_note(lang, "how_sub"))
    await screen(c, "coins", text, sub_kb(lang, back="coins"))
    await c.answer()


@r.callback_query(F.data == "inv")
async def invite_view(c: CallbackQuery, lang):
    uid = c.from_user.id
    me = await c.bot.me()
    r_ = await db.fetchrow("select count(*) a, count(*) filter (where invite_paid) b from users where invited_by=$1", uid)
    bonus = await num("invite_bonus")
    text = t(lang, "invite_text", link=f"https://t.me/{me.username}?start=ref_{uid}", a=r_["a"], b=r_["b"],
             bonus=t(lang, "invite_bonus", n=bonus, k=max(1, await num("invite_tasks"))) if bonus > 0 else "")
    await screen(c, "invite", text, sub_kb(lang, back="coins"))
    await c.answer()


# --- notification settings ---
async def notif_view(c, lang):
    off = await db.fetchval("select notif_off from users where id=$1", c.from_user.id) or []
    rows = [[B(text=("🔕 " if k in off else "✅ ") + t(lang, "nt_" + k), callback_data="nt:" + k)] for k in NOTIF_KEYS]
    rows.append([B(text="🏠", callback_data="menu")])
    await screen(c, "notif", t(lang, "notif_head"), KB(inline_keyboard=rows))
    await c.answer()


@r.callback_query(F.data == "nt")
async def notif_open(c: CallbackQuery, lang):
    await notif_view(c, lang)


@r.callback_query(F.data.startswith("nt:"))
async def notif_toggle(c: CallbackQuery, lang):
    k = c.data[3:]
    if k in NOTIF_KEYS:
        await db.execute("""update users set notif_off = case when $2 = any(notif_off) then array_remove(notif_off, $2)
            else array_append(notif_off, $2) end where id=$1""", c.from_user.id, k)
    await notif_view(c, lang)


# --- referral claims ---
async def forward_proof(bot, to_uid, from_uid, mid, fid):
    """Forwards the executor's screenshot, so the author sees who sent it. Falls back to a plain copy."""
    try:
        if mid is None:
            raise ValueError("no message id")
        await bot.forward_message(to_uid, from_uid, mid)
    except Exception:
        await bot.send_photo(to_uid, fid)


async def proof_used(file_uid, con=None):
    """Check both proof slots for the same Telegram file."""
    return await (con or db).fetchval("""select exists(select 1 from claims where proof_uid=$1)
        or exists(select 1 from claims where proof_before_uid=$1)""", file_uid)


class _ProofUsed(Exception):
    pass


async def claim_create(uid, lang, draft):
    lid = draft["lid"]
    x = await db.fetchrow("""select id, owner, price, category, chan_id, link, proof_mode from listings
        where id=$1 and status='active' and not owner_paused and not chan_check""", lid)
    if (not x or x["owner"] == uid or (draft.get("claim_link") is not None and x["link"] != draft["claim_link"])
            or (x["proof_mode"] == 2) != bool(draft.get("before"))):
        return None, t(lang, "claim_gone")
    limits = await pair_task_limits()
    if (reason := await claim_block_reason(uid, x, lang, pair_limits=limits)):
        return None, reason
    last_uid, before_uid = draft["proof_uid"], draft.get("before_uid")
    if last_uid == before_uid:
        return None, t(lang, "proof_same")
    try:
        async with db.acquire() as con:
            async with con.transaction():
                # Serialize reservations and any concurrent reuse of either screenshot.
                await con.execute("select 1 from users where id=$1 for update", x["owner"])
                await require_claim_listing(con, x, verified=False)
                if await free_coins(x["owner"], con) < x["price"]:
                    raise _NoCoins()
                if await con.fetchval("""select exists(select 1 from claims
                        where giver=$1 and listing_id=$2 and status<>'expired')""", uid, lid):
                    return None, t(lang, "claim_repeat")
                await ensure_pair_task_slot(con, uid, x["owner"], *limits)
                for file_uid in sorted({f for f in (last_uid, before_uid) if f}):
                    await con.execute("select pg_advisory_xact_lock(hashtextextended($1, 32762))", file_uid)
                    if await proof_used(file_uid, con):
                        raise _ProofUsed()
                cid = await con.fetchval(
                    """insert into claims(listing_id, giver, receiver, proof, mid, proof_before, mid_before, price,
                                          proof_uid, proof_before_uid)
                       values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) returning id""",
                    lid, uid, x["owner"], draft["proof"], draft["proof_mid"], draft.get("before"), draft.get("mid_before"),
                    x["price"], last_uid, before_uid)
    except asyncpg.UniqueViolationError:
        return None, t(lang, "claim_pair")
    except _NoCoins:
        return None, t(lang, "claim_nocoins")
    except _PairTaskLimit as e:
        return None, pair_limit_text(lang, *e.args)
    except _ListingUnavailable:
        return None, t(lang, "claim_gone")
    except _ProofUsed:
        return None, t(lang, "proof_dup")
    return (cid, x), None


def proof_flow_kb(lang, origin, rows=None):
    buttons = list(rows or [])
    if origin:
        buttons.append([B(text=t(lang, "cat_back"), callback_data=f"qb:{origin}")])
    buttons += cancel_kb(lang).inline_keyboard
    return KB(inline_keyboard=buttons)


@r.callback_query(F.data.regexp(rf"^qb:{CAT_ORIGIN}$"), flags={"navigation_feedback": True})
async def proof_back_to_catalog(c: CallbackQuery, lang, state: FSMContext):
    _, cat_, p, lid = c.data.split(":")
    if (await state.get_state() in Claim.__all_states_names__
            and (await state.get_data()).get("claim_origin") == c.data[3:]):
        await storage.clear(state.key)
    await catalog_page(c, lang, cat_, int(p), int(lid))


@r.callback_query(F.data.regexp(r"^cl:[0-9]{1,10}(?::(?:all|bot|channel|other):[0-9]{1,9})?$"))
async def claim_start(c: CallbackQuery, lang, state: FSMContext):
    _, raw, *position = c.data.split(":")
    lid = int(raw)
    origin = f"{position[0]}:{position[1]}:{lid}" if position else None
    x = await db.fetchrow("""select id, owner, proof_mode, price, category, chan_id, chan_check, link from listings
        where id=$1 and status='active' and not owner_paused""", lid)
    if not x:
        return await c.answer(t(lang, "claim_gone"), show_alert=True)
    if x["owner"] == c.from_user.id:
        return await c.answer()
    reason = await claim_block_reason(c.from_user.id, x, lang)
    if reason:
        return await c.answer(reason, show_alert=True)
    if x["chan_check"]:
        return await claim_by_subscription(c, lang, x, origin)
    step, ask = (Claim.before, "claim_before_ask") if x["proof_mode"] == 2 else (Claim.proof, "claim_ask")
    await storage.set_step(state.key, step, lid=lid, claim_link=x["link"], claim_origin=origin,
                           before=None, before_uid=None, mid_before=None, proof=None, proof_uid=None, proof_mid=None,
                           review_token=None, proof_slot=None)
    await send_screen(c.bot, c.message.chat.id, "proof", t(lang, ask), proof_flow_kb(lang, origin))
    await c.answer()


def proof_slots(draft):
    return ("b", "a") if draft.get("before") else ("a",)


async def show_proof_preview(target, lang, draft, slot):
    slots = proof_slots(draft)
    if slot not in slots:
        slot = slots[0]
    token = draft["review_token"]
    photo = draft["before"] if slot == "b" else draft["proof"]
    caption = t(lang, "proof_review", n=slots.index(slot) + 1, total=len(slots))
    rows = [[B(text="📸 " + str(i + 1), callback_data=f"qview:{token}:{s}") for i, s in enumerate(slots)]] if len(slots) > 1 else []
    rows += [[B(text=t(lang, "proof_replace"), callback_data=f"qedit:{token}:{slot}")],
             [B(text=t(lang, "proof_submit"), callback_data=f"qsend:{token}")]]
    kb = proof_flow_kb(lang, draft.get("claim_origin"), rows)
    if isinstance(target, CallbackQuery):
        msg = target.message
        try:
            return await msg.edit_media(InputMediaPhoto(media=photo, caption=caption), reply_markup=kb)
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return msg
    else:
        msg = target
    return await target.bot.send_photo(msg.chat.id, photo, caption=caption, reply_markup=kb)


@r.message(StateFilter(Claim.before, Claim.after, Claim.proof, Claim.replace), F.photo)
async def claim_collect_proof(m: Message, lang, state: FSMContext):
    draft = await state.get_data()
    if "lid" not in draft:
        await storage.clear(state.key)
        return await send_menu(m, lang)
    current = await state.get_state()
    slot = "b" if current == Claim.before.state else (draft.get("proof_slot") if current == Claim.replace.state else "a")
    kb = proof_flow_kb(lang, draft.get("claim_origin"))
    if slot not in ("b", "a") or (current == Claim.replace.state and slot not in proof_slots(draft)):
        return await m.answer(t(lang, "proof_stale"), reply_markup=kb)
    photo = m.photo[-1]
    other = draft.get("before_uid" if slot == "a" else "proof_uid")
    if other and photo.file_unique_id == other:
        return await m.answer(t(lang, "proof_same"), reply_markup=kb)
    if await proof_used(photo.file_unique_id):
        return await m.answer(t(lang, "proof_dup"), reply_markup=kb)
    fields = ({"before": photo.file_id, "before_uid": photo.file_unique_id, "mid_before": m.message_id} if slot == "b"
              else {"proof": photo.file_id, "proof_uid": photo.file_unique_id, "proof_mid": m.message_id})
    if current == Claim.before.state:
        await storage.set_step(state.key, Claim.after, **fields)
        return await m.answer(t(lang, "claim_after_ask"), reply_markup=kb)
    if current == Claim.after.state and not draft.get("before"):
        return await m.answer(t(lang, "claim_before_ask"), reply_markup=kb)
    await storage.set_step(state.key, Claim.review, review_token=os.urandom(6).hex(), **fields)
    await show_proof_preview(m, lang, await state.get_data(), slot)


@r.callback_query(Claim.review, F.data.regexp(r"^qview:[a-f0-9]{12}:[ab]$"))
async def claim_preview_view(c: CallbackQuery, lang, state: FSMContext):
    _, token, slot = c.data.split(":")
    draft = await state.get_data()
    if draft.get("review_token") != token or slot not in proof_slots(draft):
        return await c.answer(t(lang, "proof_stale"), show_alert=True)
    await show_proof_preview(c, lang, draft, slot)
    await c.answer()


@r.callback_query(Claim.review, F.data.regexp(r"^qedit:[a-f0-9]{12}:[ab]$"))
async def claim_preview_edit(c: CallbackQuery, lang, state: FSMContext):
    _, token, slot = c.data.split(":")
    draft = await state.get_data()
    slots = proof_slots(draft)
    if draft.get("review_token") != token or slot not in slots:
        return await c.answer(t(lang, "proof_stale"), show_alert=True)
    await storage.set_step(state.key, Claim.replace, proof_slot=slot)
    rows = [[B(text=t(lang, "proof_prev"), callback_data=f"qprev:{token}")]]
    await c.message.answer(t(lang, "proof_replace_ask", n=slots.index(slot) + 1, total=len(slots)),
                           reply_markup=proof_flow_kb(lang, draft.get("claim_origin"), rows))
    await c.answer()


@r.callback_query(Claim.replace, F.data.regexp(r"^qprev:[a-f0-9]{12}$"))
async def claim_preview_back(c: CallbackQuery, lang, state: FSMContext):
    draft = await state.get_data()
    if draft.get("review_token") != c.data.split(":")[1]:
        return await c.answer(t(lang, "proof_stale"), show_alert=True)
    await storage.set_step(state.key, Claim.review, review_token=os.urandom(6).hex())
    await show_proof_preview(c, lang, await state.get_data(), draft["proof_slot"])
    await c.answer()


@r.callback_query(Claim.review, F.data.regexp(r"^qsend:[a-f0-9]{12}$"))
async def claim_preview_submit(c: CallbackQuery, lang, state: FSMContext):
    draft = await state.get_data()
    token = c.data.split(":")[1]
    if draft.get("review_token") != token:
        return await c.answer(t(lang, "proof_stale"), show_alert=True)
    result, error = await claim_create(c.from_user.id, lang, draft)
    if not result:
        return await c.answer(error, show_alert=True)
    cid, listing = result
    try:
        if (await state.get_data()).get("review_token") == token:
            await storage.clear(state.key)
        text = t(lang, "claim_sent", p=calc_reward(listing["price"], await num("fee_pct")), d=await setting("claim_hours"))
        rows = claim_open_kb(lang, cid, draft.get("claim_origin")).inline_keyboard + home_kb().inline_keyboard
        await screen(c, "saved", text, KB(inline_keyboard=rows))
        await c.answer()
    finally:
        await send_claim_to_author(c.bot, cid)
        await owner_state(listing["owner"], c.bot)


@r.callback_query(F.data.regexp(r"^q(?:view|edit|prev|send):"))
async def old_proof_preview(c: CallbackQuery, lang):
    await c.answer(t(lang, "proof_stale"), show_alert=True)


@r.message(StateFilter(Claim.before, Claim.after, Claim.proof, Claim.replace))
async def claim_need_photo_msg(m: Message, lang, state: FSMContext):
    await m.answer(t(lang, "claim_need_photo"), reply_markup=proof_flow_kb(lang, (await state.get_data()).get("claim_origin")))


@r.callback_query(F.data.regexp(r"^c[fd]:\d+$"))
async def claim_answer(c: CallbackQuery, lang, state: FSMContext):
    cid = int(c.data[3:])
    row = await db.fetchrow("select status, receiver, giver from claims where id=$1", cid)
    if not row or row["receiver"] != c.from_user.id or row["status"] != "pending":
        return await c.answer(t(lang, "claim_done"), show_alert=True)
    if c.data.startswith("cf:"):
        await apply_confirmed(c.bot, cid)
        await c.answer(t(lang, "done"))
        try:
            await c.message.edit_reply_markup(reply_markup=claim_open_kb(lang, cid))
        except Exception:
            pass
        return
    lim = await num("disputes_per_10")
    if lim:
        used = await db.fetchval("""select count(*) filter (where disputed_at is not null) from
            (select disputed_at from claims where receiver=$1 and status <> 'pending' order by id desc limit 10) s""",
                                 c.from_user.id)
        if used >= lim:
            return await c.answer(t(lang, "dispute_limit", n=used), show_alert=True)
    # The buttons stay on the claim until the reason is sent: if the author cancels, they can still decide.
    await storage.set_step(state.key, Reason.text, cid=cid, amid=c.message.message_id)
    await c.message.answer(t(lang, "reason_ask"), reply_markup=cancel_kb(lang))
    await c.answer()


@r.message(Reason.text, F.text)
async def reason_text(m: Message, lang, state: FSMContext):
    reason = m.text.strip()[:300]
    if len(reason) < 3:
        return await m.answer(t(lang, "reason_ask"), reply_markup=cancel_kb(lang))
    d = await state.get_data()
    cid, amid = d.get("cid"), d.get("amid")
    await storage.clear(state.key)
    row = await db.fetchrow("""update claims set status='disputed', disputed_at=now(), reason=$2
        where id=$1 and status='pending' and receiver=$3 returning giver""", cid, reason, m.from_user.id)
    if amid:  # the claim is decided either way now: remove its buttons
        try:
            await m.bot.edit_message_reply_markup(chat_id=m.chat.id, message_id=amid, reply_markup=claim_open_kb(lang, cid))
        except Exception:
            pass
    if not row:
        return await m.answer(t(lang, "claim_done"), reply_markup=home_kb())
    try:
        giver_lang = await user_lang(row["giver"])
        await send_screen(m.bot, row["giver"], "dispute", t(giver_lang, "claim_disputed", r=esc(reason)),
                          claim_open_kb(giver_lang, cid))
    except Exception as e:
        log.warning("dispute notice to %s failed: %s", row["giver"], e)
    await notify_admins_dispute(m.bot, cid)
    await m.answer(t(lang, "dispute_sent"), reply_markup=home_kb())


@r.message(Reason.text)
async def reason_need_text(m: Message, lang):
    await m.answer(t(lang, "reason_ask"), reply_markup=cancel_kb(lang))


# --- support: the user writes, admins answer in a chat ---
def support_kb(lang):
    return KB(inline_keyboard=[[B(text=t(lang, "sup_done"), callback_data="supdone")],
                               [B(text="🏠", callback_data="menu")]])


@r.callback_query(F.data == "sup")
async def support_start(c: CallbackQuery, lang, state: FSMContext):
    await state.set_state(Support.write)
    await send_screen(c.bot, c.message.chat.id, "support", t(lang, "sup_ask"), support_kb(lang))
    await c.answer()


@r.message(Support.write)
async def support_msg(m: Message, lang, state: FSMContext):
    recent = await db.fetchval("""select count(*) from chat_msgs where uid=$1 and not from_admin
        and created > now() - make_interval(mins => $2)""", m.from_user.id, SUP_WINDOW_MIN)
    if recent >= SUP_LIMIT:
        return await m.answer(t(lang, "sup_slow"), reply_markup=support_kb(lang))
    await chat_log(m.from_user.id, False, m.text or m.caption or "[медіа]")
    for a in ADMIN_IDS:
        try:
            await m.forward(a)
            await m.bot.send_message(
                a, f"💬 Нове повідомлення від <code>{m.from_user.id}</code> @{esc(m.from_user.username or '—')}",
                reply_markup=KB(inline_keyboard=[[B(text="💬 Відкрити чат", callback_data=f"ch:{m.from_user.id}"),
                                                  B(text="👤 Картка", callback_data=f"uc:{m.from_user.id}")]]))
        except Exception:
            log.exception("could not forward support message to admin")
    await m.answer(t(lang, "sup_got"), reply_markup=support_kb(lang))


@r.callback_query(F.data == "supdone")
async def support_done(c: CallbackQuery, lang, state: FSMContext):
    await storage.clear(state.key)
    await db.execute("update chats set status='closed', updated=now() where uid=$1", c.from_user.id)
    for a in ADMIN_IDS:
        try:
            await c.bot.send_message(a, f"✅ Користувач <code>{c.from_user.id}</code> закрив питання.")
        except Exception as e:
            log.warning("admin %s not reachable: %s", a, e)
    await send_screen(c.bot, c.message.chat.id, "support", t(lang, "sup_closed"), home_kb())
    await c.answer()


# ---------- ADMIN ROUTER (ukrainian only) ----------
ar = Router()
ar.message.filter(F.from_user.id.in_(ADMIN_IDS))
ar.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

SET_NAMES = {"ttl_days": "Термін життя анкети (дні)", "report_threshold": "Поріг скарг для приховування",
             "sub_required": "Обов'язкова підписка (1 - так, 0 - ні)", "sub_channel": "Канал (@username або ID)",
             "claim_hours": "Годин на відповідь автора (автозарахування)",
             "price_max": "Максимальна ціна завдання (монет)",
             "fee_pct": "Комісія бота, % від оплати (0 = без комісії)",
             "penalty_per_strike": "Штраф за фейк (монет)",
             "start_coins": "Стартові монети новим користувачам",
             "invite_bonus": "Бонус за запрошеного друга (монет)",
             "invite_tasks": "Скільки різних авторів мають підтвердити завдання друга, щоб дати бонус",
             "boost_price": "Ціна підняття анкети в топ (0 = вимкнено)",
             "boost_hours": "Скільки годин анкета в топі",
             "open_claims_max": "Макс. відкритих заявок у виконавця (0 = без ліміту)",
             "pair_cooldown_days": "Період ліміту для одного автора, днів (0 = вимк.)",
             "pair_claims_max": "Завдань від одного автора за період (0 = без ліміту)",
             "new_days": "Скільки днів акаунт вважається новим",
             "new_daily_claims": "Ліміт заявок на добу для нових акаунтів (0 = вимк.)",
             "disputes_per_10": "Макс. спорів автора на 10 останніх заявок (0 = вимк.)",
             "watch_days": "Скільки днів бот стежить за підпискою після виплати (0 = не стежити)",
             "unsub_penalty": "Штраф за відписку (монет)",
             "unsub_limit": "Після скількох відписок завдання на підписку закриваються (0 = вимк.)",
             "listings_max": "Макс. активних анкет на користувача (0 = без ліміту)",
             "welcome_ru": "Привітання RU", "welcome_uk": "Привітання UK", "welcome_en": "Привітання EN"}

NOT_CMD = F.func(lambda m: not (m.text or "").startswith("/"))  # commands always reach their handlers
ADMIN_HELP = ("🛠 <b>Адмін-панель</b>\n\n"
              "Картка користувача: /user ID або /user @username\n"
              "Монети всім: /giveall N [причина]\n"
              "Бан: /ban ID, розбан: /unban ID")


def admin_kb():
    rows = [[("📊 Статистика", "adm:stats"), ("👥 Користувачі", "adm:users")],
            [("⚖️ Спори", "adm:disp"), ("💬 Чати", "adm:chats")],
            [("⚠️ Скарги", "adm:rep"), ("📣 Розсилка", "adm:bc")],
            [("📋 Каталог", "adm:cat"), ("📜 Журнал", "adm:log")],
            [("⚙️ Налаштування", "adm:set")]]
    return KB(inline_keyboard=[[B(text=a, callback_data=b) for a, b in row] for row in rows])


@ar.message(Command("admin"))
async def admin(m, state: FSMContext):
    await storage.clear(state.key)
    await m.answer(ADMIN_HELP, reply_markup=admin_kb())


@ar.callback_query(F.data == "adm")
async def admin_cb(c: CallbackQuery, state: FSMContext):
    await storage.clear(state.key)
    await c.message.answer(ADMIN_HELP, reply_markup=admin_kb())
    await c.answer()


@ar.message(Command("ban"))
async def ban(m, command: CommandObject):
    if not (command.args or "").strip().isdigit():
        return await m.answer("Використання: /ban ID")
    await ban_user(int(command.args))
    await alog(m.from_user.id, "ban", command.args.strip())
    await m.answer("Забанено, анкети видалено, відкриті заявки скасовано.")


@ar.message(Command("unban"))
async def unban(m, command: CommandObject):
    if not (command.args or "").strip().isdigit():
        return await m.answer("Використання: /unban ID")
    await db.execute("update users set banned=false where id=$1", int(command.args))
    _seen.pop(int(command.args), None)
    await alog(m.from_user.id, "unban", command.args.strip())
    await m.answer("Розбанено.")


# ---------- ADMIN: LISTINGS CATALOG AND JOURNAL ----------
LST_PAGE = 8
LOG_PAGE = 12
_adm_ctx = {}  # admin id -> (status filter, type filter, page) of the last list, so "back" returns to the same list
ST_LABEL = {"a": "Усі", "v": "Активні", "h": "Приховані"}
CAT_LABEL = {"all": "Усі типи", "bot": "🤖 Боти", "channel": "📢 Канали", "other": "📦 Інше", "ver": "✅ Автоперевірка"}
LOG_KINDS = {"ban": "🚫 Бан", "unban": "✅ Розбан", "coins": "🪙 Монети", "giveall": "🎁 Монети всім",
             "setting": "⚙️ Налаштування", "dispute": "⚖️ Спір", "rep_ok": "⚠️ Скарга: повернуто",
             "rep_del": "⚠️ Скарга: видалено", "listing_del": "🗑 Видалено анкету", "listing_hide": "🙈 Приховано анкету",
             "listing_show": "👁 Показано анкету", "listing_edit": "✏️ Змінено анкету", "listing_wipe": "🗑 Усі анкети автора",
             "unsub_reset": "↩️ Скинуто відписки", "broadcast": "📣 Розсилка"}


async def admin_show(c: CallbackQuery, text, kb):
    """Updates the admin's current message; falls back to a new one (e.g. when the old one is a photo)."""
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await c.message.answer(text, reply_markup=kb)


def lst_where(st, cat):
    cond = {"v": "l.status='active' and not l.owner_paused", "h": "l.status='hidden'"}.get(st, "l.status in ('active','hidden')")
    if cat in ("bot", "channel", "other"):  # cat is validated by the caller
        cond += f" and l.category='{cat}'"
    elif cat == "ver":
        cond += " and l.chan_check"
    return cond


def lst_btn(x):
    who = f"@{x['username']}" if x["username"] else str(x["owner"])
    icon = ("🙈" if x["status"] == "hidden" else ("⏸" if x["owner_paused"] else "🟢")) + ("🤖" if x["chan_check"] else "")
    return [B(text=f"#{x['id']} {icon} {x['title'][:22]} · {who}"[:60], callback_data=f"kv:{x['id']}")]


async def show_list(c: CallbackQuery, st, cat, p):
    st = st if st in ST_LABEL else "a"
    cat = cat if cat in CAT_LABEL else "all"
    where = lst_where(st, cat)
    total = await db.fetchval(f"select count(*) from listings l where {where}")
    pages = max(1, -(-total // LST_PAGE))
    p = max(0, min(p, pages - 1))
    _adm_ctx[c.from_user.id] = (st, cat, p)
    rows = await db.fetch(f"""select l.id, l.title, l.status, l.owner_paused, l.chan_check, l.owner, u.username
        from listings l join users u on u.id=l.owner where {where}
        order by l.id desc offset {p * LST_PAGE} limit {LST_PAGE}""")
    kb = [lst_btn(x) for x in rows]
    kb.append([B(text=("● " if k == st else "") + v, callback_data=f"kl:{k}:{cat}:0") for k, v in ST_LABEL.items()])
    cats = list(CAT_LABEL.items())
    for part in (cats[:3], cats[3:]):
        kb.append([B(text=("● " if k == cat else "") + v, callback_data=f"kl:{st}:{k}:0") for k, v in part])
    nav = []
    if p > 0:
        nav.append(B(text="◀️", callback_data=f"kl:{st}:{cat}:{p - 1}"))
    nav.append(B(text=f"{p + 1}/{pages}", callback_data="noop"))
    if p < pages - 1:
        nav.append(B(text="▶️", callback_data=f"kl:{st}:{cat}:{p + 1}"))
    kb.append(nav)
    kb.append([B(text="🔎 Пошук", callback_data="kq"), B(text="🚪 Адмін-панель", callback_data="adm")])
    body = f"📋 <b>Каталог анкет</b>\nЗнайдено: {total}" + ("" if rows else "\n\nНічого немає.")
    await admin_show(c, body, KB(inline_keyboard=kb))


async def last_list(c: CallbackQuery):
    st, cat, p = _adm_ctx.get(c.from_user.id, ("a", "all", 0))
    await show_list(c, st, cat, p)


async def find_listings(q):
    base = ("select l.id, l.title, l.status, l.owner_paused, l.chan_check, l.owner, u.username from listings l "
            "join users u on u.id=l.owner where l.status<>'deleted' and ")
    q = q.strip()
    if q.lstrip("-").isdigit():
        return await db.fetch(base + "(l.id=$1::bigint or l.owner=$1::bigint) order by l.id desc limit 15", int(q))
    if q.startswith("@"):
        return await db.fetch(base + "lower(u.username)=lower($1) order by l.id desc limit 15", q[1:])
    return await db.fetch(base + """(strpos(lower(l.title), lower($1)) > 0 or strpos(lower(l.link), lower($1)) > 0
        or strpos(lower(coalesce(u.username, '')), lower($1)) > 0) order by l.id desc limit 15""", q)


async def listing_card(lid):
    x = await db.fetchrow("""select l.*, u.username,
        (select count(*) from reports where listing_id=l.id) rc,
        (select count(*) from claims where listing_id=l.id) cn,
        (select count(*) from claims where listing_id=l.id and status='unsub') un
        from listings l join users u on u.id=l.owner where l.id=$1""", lid)
    if not x or x["status"] == "deleted":
        return None, None
    st = "🙈 прихована" if x["status"] == "hidden" else (t("uk", "owner_paused") if x["owner_paused"] else "🟢 активна")
    check = ("✅ підписку перевіряє бот" if x["chan_check"]
             else ("📸 скриншоти (бот не адмін каналу)" if x["category"] == "channel" or x["chan_id"] else "📸 скриншоти"))
    descr = f"{esc(x['descr'])}\n" if x["descr"] else ""
    text = (f"📋 <b>Анкета #{lid}</b> · {st}\n{t('uk', 'c_' + x['category'])} · {check}\n\n<b>{esc(x['title'])}</b>\n{descr}"
            f"🔗 <a href='{esc(x['link'])}'>{esc(x['link'][:80])}</a>\n\n"
            f"Автор: <code>{x['owner']}</code> @{esc(x['username'] or '—')} · ціна {x['price']} {COIN}\n"
            f"Скарг: {x['rc']} · заявок: {x['cn']} (відписок: {x['un']})\n"
            f"Створено {x['created']:%d.%m.%Y} · оновлено {x['updated']:%d.%m.%Y}")
    kb = KB(inline_keyboard=[
        [B(text="🗑 Видалити", callback_data=f"kd:{lid}"),
         B(text="👁 Показати" if x["status"] == "hidden" else "🙈 Приховати", callback_data=f"kh:{lid}")],
        [B(text="✏️ Назва", callback_data=f"ke:{lid}:t"), B(text="✏️ Опис", callback_data=f"ke:{lid}:d"),
         B(text="✏️ Посилання", callback_data=f"ke:{lid}:l")],
        [B(text="👤 Автор", callback_data=f"uc:{x['owner']}"),
         B(text="🗑 Усі анкети автора", callback_data=f"kw:{x['owner']}")],
        [B(text="◀️ До списку", callback_data="adm:cat")]])
    return text, kb


@ar.callback_query(F.data == "adm:cat")
async def cat_menu(c: CallbackQuery, state: FSMContext):
    await storage.clear(state.key)
    await last_list(c)
    await c.answer()


@ar.callback_query(F.data.regexp(r"^kl:[avh]:[a-z]+:\d+$"))
async def cat_list(c: CallbackQuery):
    _, st, cat, p = c.data.split(":")
    await show_list(c, st, cat, int(p))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^kv:\d+$"))
async def cat_view(c: CallbackQuery, state: FSMContext):
    await storage.clear(state.key)
    text, kb = await listing_card(int(c.data[3:]))
    if text is None:
        return await c.answer("Анкету не знайдено", show_alert=True)
    await admin_show(c, text, kb)
    await c.answer()


@ar.callback_query(F.data == "kq")
async def cat_search_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.lfind)
    await c.message.answer("🔎 Надішліть ID анкети, ID або @username автора чи частину назви / посилання:",
                           reply_markup=cancel_kb("uk"))
    await c.answer()


@ar.message(Adm.lfind, NOT_CMD)
async def cat_search(m: Message, state: FSMContext):
    q = (m.text or "").strip()
    if not q:
        return await m.answer("Надішліть текст для пошуку.")
    rows = await find_listings(q)
    await storage.clear(state.key)
    if not rows:
        return await m.answer("Нічого не знайдено.", reply_markup=KB(inline_keyboard=[
            [B(text="🔎 Ще раз", callback_data="kq"), B(text="📋 Каталог", callback_data="adm:cat")]]))
    kb = [lst_btn(x) for x in rows] + [[B(text="📋 Каталог", callback_data="adm:cat")]]
    await m.answer(f"🔎 Знайдено: {len(rows)}", reply_markup=KB(inline_keyboard=kb))


@ar.callback_query(F.data.regexp(r"^kd:\d+$"))
async def cat_del_ask(c: CallbackQuery):
    lid = int(c.data[3:])
    await c.message.answer(f"Видалити анкету #{lid}?", reply_markup=KB(inline_keyboard=[
        [B(text="🗑 Так, видалити", callback_data=f"kdy:{lid}"), B(text="Ні", callback_data=f"kv:{lid}")]]))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^kdy:\d+$"))
async def cat_del(c: CallbackQuery):
    lid = int(c.data[4:])
    owner = await db.fetchval("update listings set status='deleted' where id=$1 and status<>'deleted' returning owner", lid)
    if owner is None:
        return await c.answer("Вже видалено", show_alert=True)
    await purge_deleted()
    await refresh_owner(owner, c.bot)
    await alog(c.from_user.id, "listing_del", lid, f"автор {owner}")
    await c.answer("Видалено")
    await last_list(c)


@ar.callback_query(F.data.regexp(r"^kh:\d+$"))
async def cat_hide(c: CallbackQuery):
    lid = int(c.data[3:])
    row = await db.fetchrow("""update listings set status = case when status='hidden' then 'active' else 'hidden' end
        where id=$1 and status in ('active','hidden') returning status, owner""", lid)
    if not row:
        return await c.answer("Анкету не знайдено", show_alert=True)
    shown = row["status"] == "active"
    if shown:  # old reports would hide it again at the very next one
        await db.execute("delete from reports where listing_id=$1", lid)
    await refresh_owner(row["owner"], c.bot)
    await alog(c.from_user.id, "listing_show" if shown else "listing_hide", lid)
    text, kb = await listing_card(lid)
    await admin_show(c, text, kb)
    await c.answer("Показано" if shown else "Приховано")


@ar.callback_query(F.data.regexp(r"^ke:\d+:[tdl]$"))
async def cat_edit_ask(c: CallbackQuery, state: FSMContext):
    _, lid, f = c.data.split(":")
    ask = {"t": "нову назву (до 60 символів)", "d": "новий опис (до 300 символів, «-» щоб очистити)", "l": "нове посилання"}[f]
    await storage.set_step(state.key, Adm.ledit, lid=int(lid), f=f)
    await c.message.answer(f"✏️ Надішліть {ask} для анкети #{lid}:", reply_markup=cancel_kb("uk"))
    await c.answer()


@ar.message(Adm.ledit, F.text, NOT_CMD)
async def cat_edit_save(m: Message, state: FSMContext):
    d = await state.get_data()
    lid, f = d.get("lid"), d.get("f")
    if not lid or f not in ("t", "d", "l"):
        await storage.clear(state.key)
        return await m.answer("Сесію редагування втрачено.", reply_markup=admin_kb())
    v = m.text.strip()
    if f == "t":
        v = v[:60]
        if not v:
            return await m.answer("Назва не може бути порожньою.")
        await db.execute("update listings set title=$2 where id=$1 and status<>'deleted'", lid, v)
    elif f == "d":
        v = "" if v == "-" else v[:300]
        await db.execute("update listings set descr=$2 where id=$1 and status<>'deleted'", lid, v)
    else:
        link = normalize_link(v)
        if not link:
            return await m.answer("Не розпізнав посилання. Надішліть інше або «Відмінити».")
        chan_id, ok = await probe_channel(m.bot, link)
        try:
            await change_listing_link(lid, link, chan_id, ok)
        except _DuplicateLink:
            return await m.answer(t("uk", "dup_link"))
        except _ListingLinkBusy:
            return await m.answer(t("uk", "listing_link_busy"))
        except _ListingUnavailable:
            await storage.clear(state.key)
            return await m.answer("Анкету не знайдено.", reply_markup=admin_kb())
        v = link
    await storage.clear(state.key)
    await alog(m.from_user.id, "listing_edit", lid, f"{ {'t': 'назва', 'd': 'опис', 'l': 'посилання'}[f] }: {v[:80]}")
    text, kb = await listing_card(lid)
    await m.answer(("Збережено ✅\n\n" + text) if text else "Анкету не знайдено.", reply_markup=kb or admin_kb())


@ar.callback_query(F.data.regexp(r"^kw:\d+$"))
async def cat_wipe_ask(c: CallbackQuery):
    uid = int(c.data[3:])
    n = await db.fetchval("select count(*) from listings where owner=$1 and status<>'deleted'", uid)
    await c.message.answer(f"Видалити всі анкети автора <code>{uid}</code> ({n})?", reply_markup=KB(inline_keyboard=[
        [B(text="🗑 Так, видалити всі", callback_data=f"kwy:{uid}"), B(text="Ні", callback_data=f"uc:{uid}")]]))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^kwy:\d+$"))
async def cat_wipe(c: CallbackQuery):
    uid = int(c.data[4:])
    ids = await db.fetch("update listings set status='deleted' where owner=$1 and status<>'deleted' returning id", uid)
    await purge_deleted()
    await refresh_owner(uid, c.bot)
    await alog(c.from_user.id, "listing_wipe", uid, f"{len(ids)} анкет")
    await c.answer(f"Видалено: {len(ids)}", show_alert=True)
    await last_list(c)


@ar.callback_query(F.data.regexp(r"^ur:\d+$"))
async def unsub_reset(c: CallbackQuery):
    uid = int(c.data[3:])
    await db.execute("update users set unsubs=0 where id=$1", uid)
    await alog(c.from_user.id, "unsub_reset", uid)
    await show_card(c, uid, "Відписки скинуто")


# --- journal ---
async def show_log(c: CallbackQuery, p):
    total = await db.fetchval("select count(*) from admin_log")
    pages = max(1, -(-total // LOG_PAGE))
    p = max(0, min(p, pages - 1))
    rows = await db.fetch(f"select * from admin_log order by id desc offset {p * LOG_PAGE} limit {LOG_PAGE}")
    body = "\n".join(
        f"{x['created']:%d.%m %H:%M} · <code>{x['admin_id']}</code> · {LOG_KINDS.get(x['kind'], esc(x['kind']))}"
        f"{(' · ' + esc(x['target'])) if x['target'] else ''}{(' · ' + esc(x['note'][:90])) if x['note'] else ''}"
        for x in rows) or "Журнал порожній."
    nav = []
    if p > 0:
        nav.append(B(text="◀️", callback_data=f"lg:{p - 1}"))
    nav.append(B(text=f"{p + 1}/{pages}", callback_data="noop"))
    if p < pages - 1:
        nav.append(B(text="▶️", callback_data=f"lg:{p + 1}"))
    await admin_show(c, f"📜 <b>Журнал</b> (час UTC)\n\n{body}",
                     KB(inline_keyboard=[nav, [B(text="🚪 Адмін-панель", callback_data="adm")]]))


@ar.callback_query(F.data == "adm:log")
async def log_open(c: CallbackQuery):
    await show_log(c, 0)
    await c.answer()


@ar.callback_query(F.data.regexp(r"^lg:\d+$"))
async def log_page(c: CallbackQuery):
    await show_log(c, int(c.data[3:]))
    await c.answer()


# ---------- STATS (admin, sent as an image) ----------
ST_BG, ST_PINK, ST_GREY, ST_WHITE = (17, 17, 17), (255, 42, 138), (150, 150, 150), (245, 245, 245)
FONT_REG = ROOT_DIR / "DejaVuSans.ttf"
FONT_BOLD = ROOT_DIR / "DejaVuSans-Bold.ttf"


async def stats_data():
    row = await db.fetchrow(f"""with user_totals as (
        select count(*) total,
            count(*) filter (where banned) banned,
            count(*) filter (where created > now()-interval '1 day') n1,
            count(*) filter (where created > now()-interval '7 days') n7,
            count(*) filter (where created > now()-interval '30 days') n30,
            count(*) filter (where last_seen > now()-interval '1 day') a1,
            count(*) filter (where last_seen > now()-interval '7 days') a7,
            coalesce(sum(coins) filter (where not banned), 0) coins,
            count(*) filter (where coins < 0 and not banned) debtors,
            count(*) filter (where locked and not banned) paused
        from users
    ), listing_totals as (
        select count(*) filter (where status='active' and not owner_paused) active,
            count(*) filter (where status='hidden') hidden,
            count(*) filter (where created > now()-interval '7 days') l7
        from listings
    ), event_totals as (
        select count(*) filter (where kind='view' and created > now()-interval '1 day') v1,
            count(*) filter (where kind='view' and created > now()-interval '7 days') v7,
            count(*) filter (where kind='view') vall,
            count(*) filter (where kind='report' and created > now()-interval '7 days') r7
        from events
    ), coin_totals as (
        select coalesce(sum(delta) filter (where kind='earn'), 0) earn7,
            count(*) filter (where kind='earn') tasks7,
            coalesce(-sum(delta) filter (where kind='boost'), 0) boost7,
            coalesce(sum(delta) filter (where kind in ('admin','invite','start')), 0) gift7
        from coin_tx where created > now()-interval '7 days'
    ), signups_by_day as (
        select date_trunc('day', created)::date d, count(*) n
        from users where created > now()-interval '7 days' group by d
    )
    select user_totals.*, listing_totals.*, event_totals.*, coin_totals.*,
        (select coalesce(sum(price), 0) from claims where status in ('pending','disputed')) held,
        (select jsonb_object_agg(category, n) from ({CAT_COUNTS_SQL}) category_counts) cats,
        (select jsonb_object_agg(to_char(d, 'YYYY-MM-DD'), n) from signups_by_day) days
    from user_totals cross join listing_totals cross join event_totals cross join coin_totals""")
    result = dict(row)
    today = datetime.now(timezone.utc).date()
    by_day = json.loads(result["days"] or "{}")
    week = [today - timedelta(days=i) for i in range(6, -1, -1)]
    result["days"] = [(d.strftime("%d.%m"), by_day.get(d.isoformat(), 0)) for d in week]
    result["cats"] = json.loads(result["cats"] or "{}")
    return result


def coins_text(s):
    return ("🪙 <b>Монети</b>\n"
            f"В обігу: {s['coins']} · у резерві: {s['held']}\n"
            f"Підтверджених завдань за 7 днів: {s['tasks7']} (+{s['earn7']} {COIN})\n"
            f"Витрачено на підняття: {s['boost7']} · подаровано: {s['gift7']}\n"
            f"Анкети на паузі у {s['paused']} користувачів · у мінусі: {s['debtors']}")


def stats_text(s):
    vals = [v for _, v in s["days"]]
    mx = max(vals) or 1
    spark = "".join("▁▂▃▄▅▆▇█"[round(v / mx * 7)] for v in vals)
    cats = s["cats"]
    return (
        "📊 <b>Статистика</b>\n\n"
        "👥 <b>Користувачі</b>\n"
        f"Всього: {s['total']} · забанено: {s['banned']}\n"
        f"Нових: за добу +{s['n1']}, за тиждень +{s['n7']}, за місяць +{s['n30']}\n"
        f"Були в боті: за добу {s['a1']}, за тиждень {s['a7']}\n"
        f"Нові по днях: {spark}\n\n"
        "📋 <b>Анкети</b>\n"
        f"Активних: {s['active']} · прихованих: {s['hidden']}\n"
        f"Нових: за тиждень +{s['l7']}\n"
        f"🤖 Боти: {cats.get('bot', 0)} · 📢 Канали: {cats.get('channel', 0)} · 📦 Інше: {cats.get('other', 0)}\n\n"
        "👁 <b>Каталог</b>\n"
        f"Переглядів: за добу {s['v1']}, за тиждень {s['v7']}, за 60 днів {s['vall']}\n\n"
        "⚠️ <b>Скарги</b>\n"
        f"За тиждень: {s['r7']}\n\n" + coins_text(s)
    )


def render_stats(s):
    """Draws the statistics dashboard as a PNG (Pillow + bundled DejaVu fonts)."""
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont
    W, H = 1280, 720
    img = Image.new("RGB", (W, H), ST_BG)
    d = ImageDraw.Draw(img)
    f_title = ImageFont.truetype(str(FONT_BOLD), 52)
    f_big = ImageFont.truetype(str(FONT_BOLD), 66)
    f_lbl = ImageFont.truetype(str(FONT_REG), 26)
    f_bold = ImageFont.truetype(str(FONT_BOLD), 26)
    f_small = ImageFont.truetype(str(FONT_REG), 22)

    d.text((60, 36), "Статистика бота", font=f_title, fill=ST_PINK)

    cards = [
        ("Користувачі", s["total"], f"+{s['n7']} за тиждень"),
        ("Були в боті", s["a7"], f"за добу: {s['a1']}"),
        ("Активних анкет", s["active"], f"+{s['l7']} за тиждень"),
        ("Монет в обігу", s["coins"], f"резерв: {s['held']}"),
    ]
    cw, ch, gap, y = 280, 170, 13, 120
    for i, (lbl, val, sub) in enumerate(cards):
        x = 60 + i * (cw + gap)
        d.rounded_rectangle((x, y, x + cw, y + ch), radius=24, outline=ST_PINK, width=4)
        d.text((x + 24, y + 22), lbl, font=f_lbl, fill=ST_GREY)
        d.text((x + 24, y + 58), str(val), font=f_big, fill=ST_WHITE)
        d.text((x + 24, y + 134), sub, font=f_small, fill=ST_GREY)

    d.text((60, 330), "Нові користувачі за 7 днів", font=f_bold, fill=ST_WHITE)
    base, top = 640, 400
    vals = [v for _, v in s["days"]]
    mx = max(vals) or 1
    bw, bgap = 78, 26
    for i, (lbl, v) in enumerate(s["days"]):
        x = 60 + i * (bw + bgap)
        h = max(6, round(v / mx * (base - top))) if v else 6
        d.rounded_rectangle((x, base - h, x + bw, base), radius=10, fill=ST_PINK if v else (60, 60, 60))
        d.text((x + bw / 2, base - h - 30), str(v), font=f_bold, fill=ST_WHITE, anchor="mm")
        d.text((x + bw / 2, base + 26), lbl, font=f_small, fill=ST_GREY, anchor="mm")

    details = [
        ("Нових за добу", f"+{s['n1']}"),
        ("Нових за місяць", f"+{s['n30']}"),
        ("Переглядів за 7 днів", s["v7"]),
        ("Завдань за 7 днів", s["tasks7"]),
        ("Анкети на паузі", s["paused"]),
        ("Прихованих анкет", s["hidden"]),
        ("Скарг за тиждень", s["r7"]),
        ("Забанено", s["banned"]),
    ]
    for i, (lbl, val) in enumerate(details):
        yy = 380 + i * 36
        d.text((860, yy), lbl, font=f_lbl, fill=ST_GREY)
        d.text((1220, yy), str(val), font=f_bold, fill=ST_PINK, anchor="ra")

    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


@ar.callback_query(F.data == "adm:stats")
async def stats(c: CallbackQuery):
    s = await stats_data()
    try:
        png = await asyncio.to_thread(render_stats, s)
        await c.message.answer_photo(BufferedInputFile(png, filename="stats.png"), caption=coins_text(s), reply_markup=admin_kb())
    except Exception:
        log.exception("stats image failed, sending text instead")
        await c.message.answer(stats_text(s), reply_markup=admin_kb())
    await c.answer()


async def next_report(target):
    x = await db.fetchrow("""select l.*, (select count(*) from reports where listing_id=l.id) rc
                             from listings l where status='hidden' order by id limit 1""")
    if not x:
        return await target.answer("Черга скарг порожня ✅", reply_markup=admin_kb())
    await target.answer(
        f"#{x['id']} | автор <code>{x['owner']}</code> | скарг: {x['rc']}\n<b>{esc(x['title'])}</b>\n"
        f"{esc(x['descr'])}\n🔗 <a href='{esc(x['link'])}'>{esc(x['link'])}</a>",
        reply_markup=KB(inline_keyboard=[[B(text="✅ Повернути", callback_data=f"ao:{x['id']}"),
                                          B(text="🗑 Видалити", callback_data=f"ad:{x['id']}")],
                                         [B(text="🚫 Забанити автора", callback_data=f"ab:{x['id']}")],
                                         [B(text="✉️ Написати автору", callback_data=f"chw:{x['owner']}"),
                                          B(text="👤 Картка автора", callback_data=f"uc:{x['owner']}")]]))


@ar.callback_query(F.data == "adm:rep")
async def rep(c: CallbackQuery):
    await next_report(c.message)
    await c.answer()


@ar.callback_query(F.data.regexp(r"^a[odb]:\d+$"))
async def rep_action(c: CallbackQuery):
    act, lid = c.data[:2], int(c.data[3:])
    if act == "ao":
        await db.execute("update listings set status='active' where id=$1", lid)
        await db.execute("delete from reports where listing_id=$1", lid)
        await alog(c.from_user.id, "rep_ok", lid)
    elif act == "ad":
        await db.execute("update listings set status='deleted' where id=$1", lid)
        await purge_deleted()
        await alog(c.from_user.id, "rep_del", lid)
    else:
        owner = await db.fetchval("select owner from listings where id=$1", lid)
        if owner:
            await ban_user(owner)
            await alog(c.from_user.id, "ban", owner, f"за скаргами на анкету #{lid}")
    await c.answer("Готово")
    await next_report(c.message)


@ar.callback_query(F.data == "adm:set")
async def settings_menu(c: CallbackQuery):
    lines, rows = [], []
    for k, name in SET_NAMES.items():
        v = await setting(k)
        lines.append(f"<b>{name}</b>: {esc(v) or '—'}")
        rows.append([B(text=name, callback_data="as:" + k)])
    on = await setting("sub_required") == "1"
    rows.append([B(text="🔒 Вимкнути підписку" if on else "🔒 Увімкнути підписку", callback_data="adm:subtog")])
    rows.append([B(text="🚪 Адмін-панель", callback_data="adm")])
    await c.message.answer("⚙️ <b>Налаштування</b>\n\n" + "\n".join(lines), reply_markup=KB(inline_keyboard=rows))
    await c.answer()


@ar.callback_query(F.data == "adm:subtog")
async def sub_toggle(c: CallbackQuery):
    new = "0" if await setting("sub_required") == "1" else "1"
    await set_setting("sub_required", new)
    await alog(c.from_user.id, "setting", "sub_required", new)
    await settings_menu(c)


@ar.callback_query(F.data.startswith("as:"))
async def setting_ask(c: CallbackQuery, state: FSMContext):
    k = c.data[3:]
    if k not in SET_NAMES:
        return await c.answer()
    await storage.set_step(state.key, Adm.val, key=k)
    await c.message.answer(f"Надішліть нове значення для «{SET_NAMES[k]}» (або «-», щоб очистити):",
                           reply_markup=cancel_kb("uk"))
    await c.answer()


@ar.message(Adm.val, F.text, NOT_CMD)
async def setting_save(m, state: FSMContext):
    k = (await state.get_data()).get("key")
    if k not in SET_NAMES:
        await storage.clear(state.key)
        return await m.answer("Сесію налаштування втрачено, відкрийте її знову.", reply_markup=admin_kb())
    v = "" if m.text.strip() == "-" else m.text.strip()
    if k in NUM_KEYS and not v.isdigit():
        return await m.answer("Потрібне ціле число (0 або більше).")
    if k == "pair_claims_max":
        if not v.isdecimal():
            return await m.answer("Потрібне ціле число (0 або більше).")
        if len(v) > 19 or int(v) > 2**63 - 1:
            return await m.answer("Число завелике. Введіть менше значення або 0, щоб вимкнути ліміт.")
    if k == "sub_required" and v not in ("0", "1"):
        return await m.answer("Надішліть 0 або 1.")
    if k == "fee_pct" and int(v) > 90:
        return await m.answer("Комісія не може бути більшою за 90%.")
    if k in ("price_max", "claim_hours", "boost_hours") and int(v) < 1:
        return await m.answer("Потрібно щонайменше 1.")
    if k == "watch_days" and int(v) > 30:
        return await m.answer("Не більше 30 днів.")
    await set_setting(k, v)
    await alog(m.from_user.id, "setting", k, v[:100] or "(порожньо)")
    await storage.clear(state.key)
    await m.answer("Збережено ✅", reply_markup=admin_kb())


# --- broadcast (skips users who turned off news) ---
@ar.callback_query(F.data == "adm:bc")
async def bc_ask(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.bc)
    await c.message.answer("Надішліть текст розсилки (HTML дозволено). Її отримають усі, хто не вимкнув «Новини й розсилки».",
                           reply_markup=cancel_kb("uk"))
    await c.answer()


@ar.message(Adm.bc, F.text, NOT_CMD)
async def bc_preview(m, state: FSMContext):
    await state.update_data(text=m.html_text)
    await m.answer("Попередній перегляд:\n\n" + m.html_text,
                   reply_markup=KB(inline_keyboard=[[B(text="📣 Надіслати всім", callback_data="bc:go")],
                                                    [B(text="❌ Скасувати", callback_data="adm")]]))


BC_RECIPIENTS = "not banned and not ('news' = any(notif_off))"


async def send_bc(bot, bid, uid, text):
    """One broadcast message. Waits out Telegram's flood limit (RetryAfter) instead of skipping the user."""
    for _ in range(3):
        try:
            await bot.send_message(uid, text)
            return True
        except TelegramRetryAfter as e:
            await db.execute("update broadcasts set heartbeat=now() where id=$1 and runner=$2", bid, INSTANCE)
            await asyncio.sleep(e.retry_after + 1)
        except TelegramForbiddenError:
            return False
        except Exception as e:
            log.warning("broadcast to %s failed: %s", uid, e)
            return False
    return False


async def broadcast(bot, bid):
    """Sends a stored broadcast in user-id order and saves progress every 20 users.
    After a Render restart the new instance picks it up from the saved point (see resume_broadcasts)."""
    b = await db.fetchrow("select * from broadcasts where id=$1 and status='running' and runner=$2", bid, INSTANCE)
    if not b:
        return
    last, ok, sent = b["last_uid"], b["ok"], 0
    while True:
        ids = [x["id"] for x in await db.fetch(
            f"select id from users where id > $1 and {BC_RECIPIENTS} order by id limit 200", last)]
        if not ids:
            break
        for uid in ids:
            if await send_bc(bot, bid, uid, b["text"]):
                ok += 1
            last, sent = uid, sent + 1
            if sent % 20 == 0 and not await db.fetchval(
                    """update broadcasts set last_uid=$2, ok=$3, heartbeat=now() where id=$1 and runner=$4
                       and status='running' returning id""", bid, last, ok, INSTANCE):
                return  # another instance took over or an admin stopped it
            await asyncio.sleep(0.05)
    await db.execute("update broadcasts set status='done', finished=now(), last_uid=$2, ok=$3 where id=$1",
                     bid, last, ok)
    try:
        await bot.send_message(b["admin_id"], f"📣 Розсилку #{bid} завершено: {ok} з {b['total']}", reply_markup=admin_kb())
    except Exception as e:
        log.warning("broadcast report failed: %s", e)


async def resume_broadcasts(bot):
    """Runs once after start. Waits until the old instance (during a deploy) has surely stopped, then takes over
    broadcasts whose heartbeat went quiet."""
    await asyncio.sleep(150)
    try:
        for x in await db.fetch("""update broadcasts set runner=$1, heartbeat=now() where status='running'
                and (heartbeat is null or heartbeat < now() - interval '120 seconds') returning id""", INSTANCE):
            log.info("resuming broadcast %s", x["id"])
            _bg(broadcast(bot, x["id"]))
    except Exception:
        log.exception("could not resume broadcasts")


@ar.callback_query(F.data == "bc:go")
async def bc_go(c: CallbackQuery, state: FSMContext):
    text = (await state.get_data()).get("text")
    await storage.clear(state.key)
    if not text:
        return await c.answer("Немає тексту")
    if await db.fetchval("select exists(select 1 from broadcasts where status='running')"):
        return await c.answer("Попередня розсилка ще триває. Дочекайтеся звіту.", show_alert=True)
    total = await db.fetchval(f"select count(*) from users where {BC_RECIPIENTS}")
    bid = await db.fetchval("""insert into broadcasts(admin_id, text, total, runner, heartbeat)
        values($1,$2,$3,$4,now()) returning id""", c.from_user.id, text, total, INSTANCE)
    await alog(c.from_user.id, "broadcast", bid, f"отримувачів: {total}")
    await c.answer("Розсилаю...")
    _bg(broadcast(c.bot, bid))


# --- moderation: disputes ---
async def next_dispute(target):
    x = await db.fetchrow("select id from claims where status='disputed' order by disputed_at limit 1")
    if not x:
        return await target.answer("Спорів немає ✅", reply_markup=admin_kb())
    card = await claim_card(x["id"])
    await target.answer_photo(card["proof"], caption=dispute_caption(card), reply_markup=dispute_kb(card))


@ar.callback_query(F.data == "adm:disp")
async def disp_queue(c: CallbackQuery):
    await next_dispute(c.message)
    await c.answer()


@ar.callback_query(F.data.regexp(r"^dv:\d+:(ok|fake)$"))
async def dispute_decide(c: CallbackQuery):
    _, cid, act = c.data.split(":")
    ok = await (apply_confirmed(c.bot, int(cid), forced=True) if act == "ok" else reject_claim(c.bot, int(cid)))
    if ok:
        await alog(c.from_user.id, "dispute", cid, "зараховано" if act == "ok" else "фейк")
    await c.answer("Готово" if ok else "Вже розглянуто")
    await next_dispute(c.message)


# --- chats: support replies and personal messages to any user ---
async def chat_log(uid, from_admin, text):
    await db.execute("insert into chat_msgs(uid, from_admin, text) values($1,$2,$3)", uid, from_admin, text[:4000])
    await db.execute("""insert into chats(uid, status, updated) values($1,'open',now())
        on conflict(uid) do update set status='open', updated=now()""", uid)


def chat_kb(uid):
    return KB(inline_keyboard=[
        [B(text="✍️ Написати", callback_data=f"chw:{uid}"), B(text="👤 Картка", callback_data=f"uc:{uid}")],
        [B(text="✅ Закрити питання", callback_data=f"chx:{uid}"), B(text="🚪 Вийти", callback_data="adm")]])


async def chat_view(target, uid):
    u = await db.fetchrow("select username from users where id=$1", uid)
    st = await db.fetchval("select status from chats where uid=$1", uid) or "—"
    msgs = await db.fetch("select from_admin, text, created from chat_msgs where uid=$1 order by id desc limit 10", uid)
    body = "\n\n".join(
        f"<b>{'🛠 Адмін' if x['from_admin'] else '👤 Користувач'}</b> · {x['created']:%d.%m %H:%M}\n{esc(x['text'][:250])}"
        for x in reversed(msgs)) or "Історія порожня."
    name = esc(u["username"]) if u and u["username"] else "—"
    await target.answer(f"💬 <b>Чат з</b> <code>{uid}</code> @{name} · {st}\n\n{body}", reply_markup=chat_kb(uid))


@ar.callback_query(F.data == "adm:chats")
async def chats_list(c: CallbackQuery):
    rows = await db.fetch("""select ch.uid, u.username from chats ch left join users u on u.id=ch.uid
        where ch.status='open' order by ch.updated desc limit 15""")
    if not rows:
        await c.message.answer("Відкритих чатів немає ✅", reply_markup=admin_kb())
    else:
        kb = [[B(text=f"{x['uid']} @{x['username'] or '—'}", callback_data=f"ch:{x['uid']}")] for x in rows]
        kb.append([B(text="🚪 Адмін-панель", callback_data="adm")])
        await c.message.answer("💬 Відкриті чати (оберіть):", reply_markup=KB(inline_keyboard=kb))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^ch:\d+$"))
async def chat_open(c: CallbackQuery):
    await chat_view(c.message, int(c.data[3:]))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^chw:\d+$"))
async def chat_write(c: CallbackQuery, state: FSMContext):
    uid = int(c.data[4:])
    await storage.set_step(state.key, Adm.chat, uid=uid)
    await c.message.answer(f"✍️ Пишіть повідомлення для <code>{uid}</code>: текст, фото, відео чи файл. "
                           f"Кожне піде користувачу з кнопкою «Відповісти». «🚪 Вийти» — завершити.",
                           reply_markup=chat_kb(uid))
    await c.answer()


@ar.message(Adm.chat, NOT_CMD)
async def chat_send(m: Message, state: FSMContext):
    uid = (await state.get_data()).get("uid")
    if not uid:
        await storage.clear(state.key)
        return await m.answer("Чат не обрано.", reply_markup=admin_kb())
    lang = await user_lang(uid)
    support_open = await db.fetchval("select status='open' from chats where uid=$1", uid)
    reply_kb = KB(inline_keyboard=[[B(text=t(lang, "b_reply"), callback_data="sup")]])
    await chat_log(uid, True, m.text or m.caption or "[медіа]")
    try:
        if m.text:
            await m.bot.send_message(uid, t(lang, "sup_reply" if support_open else "adm_msg", text=m.html_text),
                                     reply_markup=reply_kb)
        else:
            await m.bot.send_message(uid, t(lang, "adm_msg_media"))
            await m.bot.copy_message(uid, m.chat.id, m.message_id, reply_markup=reply_kb)
        note = "Надіслано ✅"
    except Exception as e:
        log.info("admin message to %s failed: %s", uid, e)
        note = "Не вдалося доставити: можливо, користувач заблокував бота. Текст збережено в історії."
    await m.answer(note, reply_markup=chat_kb(uid))


@ar.callback_query(F.data.regexp(r"^chx:\d+$"))
async def chat_close(c: CallbackQuery):
    uid = int(c.data[4:])
    await db.execute("update chats set status='closed', updated=now() where uid=$1", uid)
    await notify(c.bot, uid, "sup_admin_closed")
    await c.answer("Питання закрито")
    await chat_view(c.message, uid)


# --- users: search, card, coins, personal messages ---
async def adm_notify_on(aid):
    """Admin's choice: tell users about coin changes made by this admin (default: yes)."""
    return await setting(f"admn_{aid}") != "0"


async def user_card(uid, aid):
    u = await db.fetchrow("select *, free_coins(id) f from users where id=$1", uid)
    if not u:
        return None, None
    l = await db.fetchrow("""select count(*) n, count(*) filter (where status='active' and not owner_paused) a from listings
        where owner=$1 and status<>'deleted'""", uid)
    open_n = await db.fetchval("select count(*) from claims where giver=$1 and status in ('pending','disputed')", uid)
    invited = await db.fetchval("select count(*) from users where invited_by=$1", uid)
    s = await owner_stats(uid)
    pct = f"{s['pct']}% ({s['total']})" if s["total"] else "—"
    off = ", ".join(u["notif_off"]) if u["notif_off"] else "—"
    seen = f"{u['last_seen']:%d.%m %H:%M}" if u["last_seen"] else "—"
    tx = await db.fetch("select delta, kind, note, created from coin_tx where uid=$1 order by id desc limit 5", uid)
    tx_body = "\n".join(f"{x['delta']:+d} · {x['created']:%d.%m} · {tx_label('uk', x['kind'])}"
                        f"{(' · ' + esc(x['note'][:40])) if x['note'] else ''}" for x in tx) or "—"
    text = (f"👤 <code>{uid}</code> @{esc(u['username'] or '—')} · мова: {u['lang'] or '—'}\n"
            f"🪙 Монет: <b>{u['coins']}</b> · у резерві: {u['coins'] - u['f']} · вільно: <b>{u['f']}</b>"
            f"{' · ⏸ анкети на паузі' if u['locked'] else ''}\n"
            f"🏆 Рейтинг: {u['rating']} · ⚠️ Фейків: {u['fakes']} · 👍 Погоджує: {pct}\n"
            f"📋 Анкет: {l['n']} (активних {l['a']}) · відкритих заявок: {open_n} · відписок: {u['unsubs']}\n"
            f"🤝 Запросив: {invited} · запрошений: {('<code>' + str(u['invited_by']) + '</code>') if u['invited_by'] else '—'}\n"
            f"🔕 Вимкнені сповіщення: {off}\n"
            f"📅 З нами з {u['created']:%d.%m.%Y} · був: {seen}\n"
            f"Правила: {'так' if u['rules_ok'] else 'ні'} · Бан: {'так' if u['banned'] else 'ні'}\n\n"
            f"<b>Останні операції</b>\n{tx_body}")
    on = await adm_notify_on(aid)
    kb = KB(inline_keyboard=[
        [B(text=f"{COIN} +1", callback_data=f"ua:{uid}:1"), B(text=f"{COIN} +5", callback_data=f"ua:{uid}:5"),
         B(text=f"{COIN} +10", callback_data=f"ua:{uid}:10")],
        [B(text=f"{COIN} −1", callback_data=f"ua:{uid}:-1"), B(text=f"{COIN} −5", callback_data=f"ua:{uid}:-5"),
         B(text=f"{COIN} −10", callback_data=f"ua:{uid}:-10")],
        [B(text="✏️ Своя сума і причина", callback_data=f"uq:{uid}")],
        [B(text=f"{'🔔' if on else '🔕'} Повідомляти користувача про зміну монет: {'так' if on else 'ні'}",
           callback_data=f"un:{uid}")],
        [B(text="✉️ Написати", callback_data=f"chw:{uid}"), B(text="💬 Історія чату", callback_data=f"ch:{uid}")],
        *([[B(text=f"↩️ Скинути відписки ({u['unsubs']})", callback_data=f"ur:{uid}")]] if u["unsubs"] else []),
        [B(text="✅ Розбанити" if u["banned"] else "🚫 Забанити", callback_data=f"ub:{uid}")],
        [B(text="🔄 Оновити", callback_data=f"uc:{uid}"), B(text="🚪 Адмін-панель", callback_data="adm")]])
    return text, kb


async def show_card(c: CallbackQuery, uid, note=None):
    text, kb = await user_card(uid, c.from_user.id)
    if text is None:
        return await c.answer("Користувача не знайдено", show_alert=True)
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            await c.message.answer(text, reply_markup=kb)
    await c.answer(note or "")


async def find_users(q):
    q = q.strip()
    if q.lstrip("-").isdigit():
        return await db.fetch("select id, username, coins from users where id=$1", int(q))
    q = q.lstrip("@")
    rows = await db.fetch("select id, username, coins from users where lower(username)=lower($1)", q)
    if rows:
        return rows
    return await db.fetch("select id, username, coins from users where username ilike $1 order by last_seen desc nulls last limit 10",
                          f"%{q}%")


def users_kb(rows):
    kb = [[B(text=f"{x['id']} @{x['username'] or '—'} · {x['coins']} {COIN}", callback_data=f"uc:{x['id']}")] for x in rows]
    kb.append([B(text="🚪 Адмін-панель", callback_data="adm")])
    return KB(inline_keyboard=kb)


@ar.callback_query(F.data == "adm:users")
async def users_menu(c: CallbackQuery, state: FSMContext):
    await state.set_state(Adm.find)
    rows = await db.fetch("select id, username, coins from users where not banned order by last_seen desc nulls last limit 10")
    await c.message.answer("👥 <b>Користувачі</b>\n\nНадішліть ID, @username (або частину імені) чи перешліть повідомлення "
                           "користувача, щоб відкрити картку. Нижче — останні активні:", reply_markup=users_kb(rows))
    await c.answer()


@ar.message(Adm.find, NOT_CMD)
async def users_find(m: Message, state: FSMContext):
    origin = getattr(m, "forward_origin", None)
    sender = getattr(origin, "sender_user", None)
    if sender:
        rows = await db.fetch("select id, username, coins from users where id=$1", sender.id)
    elif m.text:
        rows = await find_users(m.text)
    else:
        return await m.answer("Надішліть ID, @username або перешліть повідомлення.")
    if not rows:
        return await m.answer("Нікого не знайдено. Спробуйте ще раз або натисніть «🚪 Адмін-панель».", reply_markup=users_kb([]))
    if len(rows) == 1:
        await storage.clear(state.key)
        text, kb = await user_card(rows[0]["id"], m.from_user.id)
        return await m.answer(text, reply_markup=kb)
    await m.answer("Знайдено кілька, оберіть:", reply_markup=users_kb(rows))


@ar.message(Command("user"))
async def user_info(m: Message, command: CommandObject):
    rows = await find_users(command.args or "") if (command.args or "").strip() else []
    if not rows:
        return await m.answer("Використання: /user ID або /user @username. Нікого не знайдено.")
    if len(rows) > 1:
        return await m.answer("Знайдено кілька, оберіть:", reply_markup=users_kb(rows))
    text, kb = await user_card(rows[0]["id"], m.from_user.id)
    await m.answer(text, reply_markup=kb)


@ar.callback_query(F.data.regexp(r"^uc:\d+$"))
async def user_card_cb(c: CallbackQuery, state: FSMContext):
    if await state.get_state() == Adm.find.state:
        await storage.clear(state.key)
    await show_card(c, int(c.data[3:]))


async def admin_adjust(bot, aid, uid, delta, note=None):
    """Adds or removes coins on behalf of an admin, journals it and (if the admin chose so) tells the user."""
    async with db.acquire() as con:
        async with con.transaction():
            if not await con.fetchval("select exists(select 1 from users where id=$1)", uid):
                return False
            await add_coins(con, uid, delta, "admin", admin_id=aid, note=note)
    await alog(aid, "coins", uid, f"{delta:+d}" + (f" {note}" if note else ""))
    if await adm_notify_on(aid):
        lang = await user_lang(uid)
        await notify(bot, uid, "n_admin_add" if delta > 0 else "n_admin_sub", n=abs(delta), f=await free_coins(uid),
                     note=t(lang, "n_note", r=esc(note)) if note else "")
    await refresh_owner(uid, bot)
    return True


@ar.callback_query(F.data.regexp(r"^ua:\d+:-?\d+$"))
async def user_adjust(c: CallbackQuery):
    _, uid, d = c.data.split(":")
    ok = await admin_adjust(c.bot, c.from_user.id, int(uid), int(d))
    await show_card(c, int(uid), f"{int(d):+d} {COIN}" if ok else "Користувача не знайдено")


@ar.callback_query(F.data.regexp(r"^un:\d+$"))
async def user_notify_toggle(c: CallbackQuery):
    on = await adm_notify_on(c.from_user.id)
    await set_setting(f"admn_{c.from_user.id}", "0" if on else "1")
    await show_card(c, int(c.data[3:]), "Сповіщення вимкнено" if on else "Сповіщення увімкнено")


@ar.callback_query(F.data.regexp(r"^uq:\d+$"))
async def user_custom_ask(c: CallbackQuery, state: FSMContext):
    uid = int(c.data[3:])
    await storage.set_step(state.key, Adm.coins, uid=uid)
    await c.message.answer(f"✏️ Надішліть суму для <code>{uid}</code> і, за бажанням, причину. Приклади:\n"
                           f"<code>+20 бонус за активність</code>\n<code>-3 фейкові скріни</code>\n\n"
                           f"Причину користувач побачить, якщо сповіщення увімкнено.", reply_markup=cancel_kb("uk"))
    await c.answer()


@ar.message(Adm.coins, F.text, NOT_CMD)
async def user_custom_save(m: Message, state: FSMContext):
    uid = (await state.get_data()).get("uid")
    mt = re.fullmatch(r"\s*([+-]?\d{1,6})(?:\s+(.+))?", m.text, re.S)
    if not uid or not mt or int(mt.group(1)) == 0:
        return await m.answer("Формат: <code>+20 причина</code> або <code>-3</code>. Сума не може бути 0.",
                              reply_markup=cancel_kb("uk"))
    await storage.clear(state.key)
    d, note = int(mt.group(1)), (mt.group(2) or "").strip()[:200] or None
    ok = await admin_adjust(m.bot, m.from_user.id, uid, d, note)
    text, kb = await user_card(uid, m.from_user.id)
    await m.answer((f"Готово: {d:+d} {COIN} ✅\n\n" + text) if ok else "Користувача не знайдено.", reply_markup=kb)


@ar.callback_query(F.data.regexp(r"^ub:\d+$"))
async def user_ban_ask(c: CallbackQuery):
    uid = int(c.data[3:])
    if await db.fetchval("select banned from users where id=$1", uid):
        await db.execute("update users set banned=false where id=$1", uid)
        _seen.pop(uid, None)
        await alog(c.from_user.id, "unban", uid)
        return await show_card(c, uid, "Розбанено")
    await c.message.answer(f"Забанити <code>{uid}</code>? Анкети буде видалено, відкриті заявки скасовано.",
                           reply_markup=KB(inline_keyboard=[[B(text="🚫 Так, забанити", callback_data=f"ubc:{uid}"),
                                                             B(text="Ні", callback_data=f"uc:{uid}")]]))
    await c.answer()


@ar.callback_query(F.data.regexp(r"^ubc:\d+$"))
async def user_ban_do(c: CallbackQuery):
    uid = int(c.data[4:])
    await ban_user(uid)
    await alog(c.from_user.id, "ban", uid)
    await show_card(c, uid, "Забанено")


@ar.message(Command("giveall"))
async def give_all(m: Message, command: CommandObject):
    mt = re.fullmatch(r"\s*([+-]?\d{1,4})(?:\s+(.+))?", command.args or "", re.S)
    if not mt or int(mt.group(1)) == 0:
        return await m.answer("Використання: /giveall N [причина], наприклад <code>/giveall 2 старт монет</code>")
    d, note = int(mt.group(1)), (mt.group(2) or "").strip()[:200] or None
    await alog(m.from_user.id, "giveall", "усі", f"{d:+d}" + (f" {note}" if note else ""))
    await m.answer(f"Нараховую {d:+d} {COIN} усім незабаненим…")
    _bg(give_all_task(m.bot, m.from_user.id, d, note))


async def give_all_task(bot, aid, d, note):
    async with db.acquire() as con:
        async with con.transaction():
            ids = [x["id"] for x in await con.fetch("update users set coins=coins+$1 where not banned returning id", d)]
            await con.execute("""insert into coin_tx(uid, delta, kind, admin_id, note)
                select id, $1, 'admin', $2, $3 from users where id = any($4::bigint[])""", d, aid, note, ids)
    tell = await adm_notify_on(aid)
    for uid in ids:
        if tell:
            lang = await user_lang(uid)
            await notify(bot, uid, "n_admin_add" if d > 0 else "n_admin_sub", n=abs(d), f=await free_coins(uid),
                         note=t(lang, "n_note", r=esc(note)) if note else "")
            await asyncio.sleep(0.05)
    for x in await db.fetch("select id from users where not banned and (locked or $1 < 0)", d):
        await refresh_owner(x["id"], bot)
    await bot.send_message(aid, f"✅ Нараховано {d:+d} {COIN} для {len(ids)} користувачів"
                                f"{' (з повідомленням)' if tell else ' (без повідомлення)'}.", reply_markup=admin_kb())


# ---------- BACKGROUND JOBS ----------
_tasks = set()


def _bg(coro):
    """Runs a long job (broadcast, mass coins) without blocking the webhook answer."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def send_digests(bot):
    """Once a day (09–21 Kyiv time) tells active users how many new listings appeared. Users can turn it off."""
    if not 6 <= datetime.now(timezone.utc).hour <= 18:
        return
    rows = await db.fetch("""select u.id, u.lang, (select count(*) from listings l join users o on o.id=l.owner
            where l.created > coalesce(u.digest_at, now() - interval '1 day') and l.owner <> u.id
              and l.status='active' and not l.owner_paused and not o.banned and free_coins(l.owner) >= l.price) n
        from users u where not u.banned and u.lang is not null and not ('digest' = any(u.notif_off))
          and coalesce(u.digest_at, '-infinity'::timestamptz) < now() - interval '23 hours'
          and u.last_seen > now() - interval '14 days' and u.created < now() - interval '1 day'
        limit 300""")
    for x in rows:
        await db.execute("update users set digest_at=now() where id=$1", x["id"])
        if x["n"]:
            lang = x["lang"] if x["lang"] in LANGS else "ru"
            await notify(bot, x["id"], "n_digest", cat="digest", n=x["n"],
                         kb=KB(inline_keyboard=[[B(text=t(lang, "b_cat"), callback_data="cat")]]))
            await asyncio.sleep(0.05)


_db_health = {"ok": True, "at": None}  # filled by the hourly loop; /health reads it without touching Neon


async def check_db():
    try:
        await db.fetchval("select 1")
        _db_health.update(ok=True, at=datetime.now(timezone.utc))
    except Exception:
        _db_health.update(ok=False, at=datetime.now(timezone.utc))
        log.exception("database check failed")


async def cleanup_loop(bot: Bot):
    while True:
        await check_db()
        prune_caches()
        try:
            ttl = await num("ttl_days")
            rows = await db.fetch(
                """select l.id, l.owner, l.title, u.lang from listings l join users u on u.id=l.owner
                   where not l.warned and l.status<>'deleted' and l.updated < now() - make_interval(days => $1)""", max(ttl - 1, 0))
            for x in rows:
                lang = x["lang"] if x["lang"] in LANGS else "ru"
                await notify(bot, x["owner"], "expiring", cat="listing", img="expire", t=esc(x["title"]),
                             kb=KB(inline_keyboard=[[B(text=t(lang, "renew"), callback_data=f"lr:{x['id']}")]]))
                await db.execute("update listings set warned=true where id=$1", x["id"])
            await db.execute("update listings set status='deleted' where status<>'deleted' and updated < now() - make_interval(days => $1)", ttl)
            await purge_deleted()
        except Exception:
            log.exception("cleanup failed")
        await claims_expiry(bot)
        try:
            await send_digests(bot)
        except Exception:
            log.exception("digest failed")
        try:  # Neon free has a storage limit: keep only recent history
            await db.execute("delete from events where created < now() - interval '60 days'")
            await db.execute("delete from fsm where updated < now() - interval '7 days'")
        except Exception:
            log.exception("housekeeping failed")
        await asyncio.sleep(3600)


# ---------- STARTUP ----------
async def on_startup(bot: Bot, dispatcher: Dispatcher):
    global db
    db = await asyncpg.create_pool(DSN, min_size=1, max_size=5, statement_cache_size=statement_cache_size(DSN))
    await migrate()
    await _load_settings()
    # Keep updates that came while Render was asleep or restarting: they are processed after start.
    await bot.set_webhook(f"{BASE_URL}/webhook", secret_token=SECRET, drop_pending_updates=False,
                          allowed_updates=dispatcher.resolve_used_update_types())
    _bg(cleanup_loop(bot))
    _bg(resume_broadcasts(bot))
    _bg(watch_loop(bot))
    log.info("bot started (instance %s)", INSTANCE)


async def on_shutdown(bot: Bot):
    for task in list(_tasks):
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    if db:
        await db.close()
    log.info("bot stopped")


async def health(_):
    # UptimeRobot pings this every few minutes. It does not query Neon (so Neon can sleep and save compute hours);
    # it reports the result of the hourly database check instead.
    if not _db_health["ok"]:
        return web.Response(status=503, text=f"database error at {_db_health['at']:%Y-%m-%d %H:%M} UTC")
    return web.Response(text="ok")


def main():
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    dp = Dispatcher(storage=storage)
    dp.message.outer_middleware(Mw())
    dp.callback_query.outer_middleware(CallbackTiming())
    dp.callback_query.outer_middleware(Mw())
    dp.include_router(ar)
    dp.include_router(r)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    app = web.Application()
    app.router.add_get("/health", health)
    SimpleRequestHandler(dp, bot, secret_token=SECRET).register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
