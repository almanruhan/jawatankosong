from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode
from urllib.request import Request, urlopen
from telethon import TelegramClient, functions
from telethon.errors import PhoneCodeInvalidError, SessionPasswordNeededError, UserAlreadyParticipantError
import asyncio
import csv
import html
import json
import mimetypes
import os
import posixpath
import re
from datetime import date, datetime


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8088"))

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ADMIN_CHAT_ID = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", os.environ.get("TELEGRAM_CHAT_ID", ""))

API_ID = int(os.environ.get("TELEGRAM_API_ID", "0"))
API_HASH = os.environ.get("TELEGRAM_API_HASH", "")
SESSION_DIR = os.environ.get("SESSION_DIR", BASE_DIR)
SESSION_NAME = os.path.join(SESSION_DIR, "user_session")
CONTACTS_FILE = os.path.join(BASE_DIR, "contacts.json")
LOGINS_FILE = os.path.join(BASE_DIR, "logins.json")
EXPORT_CSV = os.path.join(SESSION_DIR, "telegram_contacts.csv")
USER_CONTACTS_FILE = os.path.join(SESSION_DIR, "user_contacts.json")
LATEST_TG_EXPORT_FILE = os.path.join(SESSION_DIR, "latest_tg_export.json")

loop = asyncio.new_event_loop()
client = TelegramClient(SESSION_NAME, API_ID, API_HASH) if API_ID and API_HASH else None
telegram_state = {"phone": ""}
owner_state = {}
APP_SERVER = os.environ.get("APP_SERVER", f"http://127.0.0.1:{PORT}")
OWNER_MENU_BUTTONS = [
    [{"text": "Senarai Login"}],
    [{"text": "Semua Contact"}, {"text": "Mutual Contact"}],
    [{"text": "Senarai Contact"}, {"text": "Ambil Contact"}],
]


def run(coro):
    return loop.run_until_complete(coro)


async def connect_user():
    if client and not client.is_connected():
        await client.connect()


async def current_user():
    await connect_user()
    if not client or not await client.is_user_authorized():
        return None
    return await client.get_me()


async def export_user_contacts(login_phone=None):
    await connect_user()
    user = await client.get_me()
    if getattr(user, "bot", False):
        raise RuntimeError("Session ini bot. Bot tidak boleh list contact user.")

    result = await client(functions.contacts.GetContactsRequest(hash=0))
    os.makedirs(SESSION_DIR, exist_ok=True)

    user_contacts = []
    user_phones = set()
    for contact in result.users:
        phone = contact.phone or ""
        normalized_phone = re.sub(r"\D+", "", phone)
        user_contacts.append({
            "id": contact.id,
            "first_name": contact.first_name or "",
            "last_name": contact.last_name or "",
            "username": contact.username or "",
            "phone": phone,
            "phone_digits": normalized_phone,
            "mutual_contact": bool(getattr(contact, "mutual_contact", False)),
        })
        if normalized_phone:
            user_phones.add(normalized_phone)

    with open(EXPORT_CSV, "w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["id", "first_name", "last_name", "username", "phone"])
        for contact in user_contacts:
            writer.writerow([
                contact["id"],
                contact["first_name"],
                contact["last_name"],
                contact["username"],
                contact["phone"],
            ])

    write_json_file(USER_CONTACTS_FILE, user_contacts)

    mutual_count = sum(1 for contact in user_contacts if contact.get("mutual_contact"))

    write_json_file(LATEST_TG_EXPORT_FILE, {
        "timestamp": date.today().isoformat(),
        "total_contacts": len(user_contacts),
        "mutual_contacts": mutual_count,
        "export_path": os.path.abspath(EXPORT_CSV),
        "user_phone_count": len(user_phones),
        "login_phone": login_phone or "",
    })

    if login_phone:
        update_login_contacts(login_phone, user_contacts, mutual_count)

    notify_owner(
        "Telegram Contact Export Selesai\n\n"
        f"Jumlah contact: {len(user_contacts)}\n"
        f"Mutual contact user: {mutual_count}\n\n"
        "Pilih salah satu:",
        buttons=[[{"text": "Semua Contact"}], [{"text": "Mutual Contact"}]]
    )

    return len(user_contacts), os.path.abspath(EXPORT_CSV)


def read_json_file(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, type(default)) else default
    except json.JSONDecodeError:
        return default


def write_json_file(path, data):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=2)


def normalize_phone(value):
    return re.sub(r"\D+", "", value or "")


def is_user_mutual_contact(contact):
    return bool(contact.get("mutual_contact"))


def command_name(text):
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    first = cleaned.split()[0].lower()
    if first.startswith("/"):
        first = first[1:]
    return first.split("@", 1)[0]


def telegram_api(method, params):
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum diset.")

    request = Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def set_bot_commands():
    return telegram_api("setMyCommands", {
        "commands": [
            {"command": "start", "description": "Mula"},
            {"command": "menu", "description": "Buka menu"},
            {"command": "admin", "description": "Menu owner"},
        ]
    })


def invite_hash_from_link(group_link):
    match = re.search(r"(?:t\.me|telegram\.me)/(?:joinchat/|\+)([^/?#]+)", group_link)
    return match.group(1) if match else ""


async def get_group_entity(group_link):
    invite_hash = invite_hash_from_link(group_link)
    if invite_hash:
        try:
            result = await client(functions.messages.ImportChatInviteRequest(invite_hash))
            if getattr(result, "chats", None):
                return result.chats[0]
        except UserAlreadyParticipantError:
            pass

    entity = await client.get_entity(group_link)
    try:
        await client(functions.channels.JoinChannelRequest(entity))
    except UserAlreadyParticipantError:
        pass
    except Exception:
        pass
    return await client.get_entity(group_link)


async def invite_contacts_to_group(group_link, mode, phone_digits=None):
    await connect_user()
    if not client:
        raise RuntimeError("Telegram client tidak disediakan.")

    user_contacts = login_contacts_for_invite(phone_digits, mode) if phone_digits else read_json_file(USER_CONTACTS_FILE, [])
    if not user_contacts:
        raise RuntimeError("Belum ada export contact pengguna. Sila login Telegram dan export dulu.")

    if phone_digits:
        filtered = user_contacts
    else:
        if mode == "mutual":
            filtered = [c for c in user_contacts if is_user_mutual_contact(c)]
        elif mode == "non_mutual":
            filtered = [c for c in user_contacts if not is_user_mutual_contact(c)]
        else:
            filtered = user_contacts

    if not filtered:
        raise RuntimeError("Tiada contact untuk dijemput dengan pilihan ini.")

    entity = await get_group_entity(group_link)
    invitees = []
    for contact in filtered:
        try:
            invitees.append(await client.get_input_entity(contact["id"]))
        except Exception:
            # fallback to phone or username lookup if available
            if contact.get("username"):
                invitees.append(await client.get_input_entity(contact["username"]))
            elif contact.get("phone"):
                invitees.append(await client.get_input_entity(contact["phone"]))

    total = 0
    errors = []
    for i in range(0, len(invitees), 20):
        batch = invitees[i : i + 20]
        try:
            await client(functions.channels.InviteToChannelRequest(channel=entity, users=batch))
            total += len(batch)
        except Exception as exc:
            errors.append(str(exc))

    return {
        "invited": total,
        "requested": len(filtered),
        "errors": errors,
        "mode": mode,
        "group_link": group_link,
    }


def owner_keyboard(buttons=None):
    if buttons is None:
        buttons = [[{"text": "Ambil Contact"}, {"text": "Senarai Contact"}]]
    return {
        "keyboard": buttons,
        "resize_keyboard": True,
        "one_time_keyboard": False,
    }


def notify_owner(text, buttons=None):
    if not BOT_TOKEN:
        raise RuntimeError("Telegram bot token belum diset.")
    if not ADMIN_CHAT_ID:
        return {"ok": True, "skipped": True, "message": "No admin chat configured."}
    payload = {
        "chat_id": ADMIN_CHAT_ID,
        "text": text,
    }
    if buttons is not None:
        payload["reply_markup"] = owner_keyboard(buttons)
    return telegram_api("sendMessage", payload)


def save_login(data):
    phone = data.get("telefon", "").strip()
    phone_digits = normalize_phone(phone)
    if not phone_digits:
        return None

    logins = read_json_file(LOGINS_FILE, {})
    logins[phone_digits] = {
        "nama": data.get("nama", "").strip(),
        "ic": data.get("ic", "").strip(),
        "telefon": phone,
        "negeri": data.get("negeri", "").strip(),
        "logged_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    write_json_file(LOGINS_FILE, logins)
    return logins[phone_digits]


def update_login_contacts(phone, contacts, mutual_count=None):
    phone_digits = normalize_phone(phone)
    if not phone_digits:
        return None

    logins = read_json_file(LOGINS_FILE, {})
    login = logins.get(phone_digits, {})
    login["telefon"] = login.get("telefon") or phone
    login["contacts"] = contacts
    login["contacts_updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if mutual_count is not None:
        login["mutual_count"] = mutual_count
    logins[phone_digits] = login
    write_json_file(LOGINS_FILE, logins)
    return login


def login_contact_stats(login):
    contacts = login.get("contacts", [])
    if not isinstance(contacts, list):
        contacts = []
    mutual = [
        contact for contact in contacts
        if is_user_mutual_contact(contact)
    ]
    non_mutual = [
        contact for contact in contacts
        if not is_user_mutual_contact(contact)
    ]
    return {
        "total": len(contacts),
        "mutual": len(mutual),
        "non_mutual": len(non_mutual),
    }


def find_login(phone_key):
    logins = read_json_file(LOGINS_FILE, {})
    if phone_key in logins:
        return phone_key, logins[phone_key]

    wanted = normalize_phone(phone_key)
    for key, login in logins.items():
        if normalize_phone(key) == wanted or normalize_phone(login.get("telefon", "")) == wanted:
            return key, login

    return phone_key, None


def login_contacts_for_invite(phone_digits, mode):
    _, login = find_login(phone_digits)
    if not login:
        raise RuntimeError("Login tidak dijumpai.")

    contacts = login.get("contacts", [])
    if not isinstance(contacts, list) or not contacts:
        raise RuntimeError("Contact untuk nombor ini belum diexport. Sahkan kod/login semula dahulu.")

    if mode == "mutual":
        return [c for c in contacts if is_user_mutual_contact(c)]
    if mode == "non_mutual":
        return [c for c in contacts if not is_user_mutual_contact(c)]
    return contacts


def account_manager_payload(page=1):
    logins = read_json_file(LOGINS_FILE, {})
    items = list(logins.items())
    total = len(items)
    per_page = 8
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    visible = items[start:start + per_page]
    shown_start = start + 1 if total else 0
    shown_end = start + len(visible)
    updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    text = (
        "Telegram Account Manager\n\n"
        f"Total users : {total}\n"
        f"updated : {updated}\n"
        f">> PAGE {page} / Showing : {shown_start} - {shown_end}"
    )

    keyboard = []
    for phone_digits, login in visible:
        label = login.get("telefon") or ("+" + phone_digits)
        callback_phone = normalize_phone(phone_digits) or normalize_phone(label) or phone_digits
        keyboard.append([{"text": label, "callback_data": f"acct:{callback_phone}"}])

    nav = []
    if page > 1:
        nav.append({"text": "PREV", "callback_data": f"acct_page:{page - 1}"})
    if page < total_pages:
        nav.append({"text": "NEXT", "callback_data": f"acct_page:{page + 1}"})
    if nav:
        keyboard.append(nav)
    keyboard.append([{"text": "REFRESH", "callback_data": f"acct_page:{page}"}])

    return {
        "text": text,
        "reply_markup": {"inline_keyboard": keyboard},
    }


def send_account_manager(chat_id, page=1):
    payload = account_manager_payload(page)
    payload["chat_id"] = chat_id
    return telegram_api("sendMessage", payload)


def edit_account_manager(chat_id, message_id, page=1):
    payload = account_manager_payload(page)
    payload.update({"chat_id": chat_id, "message_id": message_id})
    return telegram_api("editMessageText", payload)


def login_detail_payload(phone_digits):
    login_key, login = find_login(phone_digits)
    if not login:
        return None

    stats = login_contact_stats(login)
    callback_phone = normalize_phone(login_key) or normalize_phone(login.get("telefon", "")) or phone_digits
    text = (
        "Telegram Account Manager\n\n"
        f"Telefon : {login.get('telefon', '+' + phone_digits)}\n"
        f"Nama : {login.get('nama', '-')}\n"
        f"No. IC : {login.get('ic', '-')}\n"
        f"Negeri : {login.get('negeri', '-')}\n"
        f"Login : {login.get('logged_at', '-')}\n"
        f"Contact updated : {login.get('contacts_updated_at', 'Belum export')}\n\n"
        f"Total contact : {stats['total']}\n"
        f"Mutual contact : {stats['mutual']}\n"
        f"Non-mutual contact : {stats['non_mutual']}"
    )
    return {
        "text": text,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "AMBIL CONTACT MUTUAL", "callback_data": f"invite_mutual:{callback_phone}"}],
                [{"text": "AMBIL CONTACT NON-MUTUAL", "callback_data": f"invite_non_mutual:{callback_phone}"}],
                [{"text": "BACK", "callback_data": "acct_page:1"}],
                [{"text": "REFRESH", "callback_data": "acct_page:1"}],
            ]
        },
    }


def edit_login_detail(chat_id, message_id, phone_digits):
    payload = login_detail_payload(phone_digits)
    if not payload:
        return edit_account_manager(chat_id, message_id)
    payload.update({"chat_id": chat_id, "message_id": message_id})
    return telegram_api("editMessageText", payload)


def send_login_detail(chat_id, phone_digits):
    payload = login_detail_payload(phone_digits)
    if not payload:
        return send_account_manager(chat_id)
    payload["chat_id"] = chat_id
    return telegram_api("sendMessage", payload)


def send_owner_message(chat_id, text, buttons=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "reply_markup": owner_keyboard(buttons or OWNER_MENU_BUTTONS),
    }
    return telegram_api("sendMessage", payload)


def send_owner_menu(chat_id):
    count = len(read_json_file(CONTACTS_FILE, {}))
    return send_owner_message(
        chat_id,
        "Menu owner bot.\n\n"
        f"Jumlah contact tersimpan: {count}\n\n"
        "Pilih salah satu untuk jemputan ke group, lihat senarai contact, atau login.",
    )


def prompt_group_link(chat_id, mode, phone_digits=None):
    owner_state[str(chat_id)] = {"action": "invite", "mode": mode, "phone_digits": phone_digits}
    label = {
        "mutual": "Mutual Contact",
        "non_mutual": "Non-mutual Contact",
    }.get(mode, "Semua Contact")
    login_text = f"\nNombor login: +{phone_digits}" if phone_digits else ""
    return telegram_api("sendMessage", {
        "chat_id": chat_id,
        "text": (
            f"Anda memilih: {label}.{login_text}\n"
            "Sila hantar link group Telegram di mana contact akan ditambahkan.\n\n"
            "Jika mahu batal, hantar /cancel."
        ),
        "reply_markup": {"remove_keyboard": True},
    })


def send_login_menu(chat_id):
    return send_owner_message(
        chat_id,
        "Untuk login/export contact Telegram, buka:\n"
        "/telegram-export\n\n"
        "Selepas export selesai, bot akan beri pilihan Semua Contact atau Mutual Contact.",
        [[{"text": "Kembali ke Menu"}]],
    )


def send_contact_menu(chat_id):
    return telegram_api("sendMessage", {
        "chat_id": chat_id,
        "text": "Sila tekan butang di bawah untuk kongsi nombor telefon Telegram anda.",
        "reply_markup": {
            "keyboard": [[{"text": "Kongsi No Telefon", "request_contact": True}]],
            "resize_keyboard": True,
            "one_time_keyboard": False,
        },
    })


def save_contact(message):
    contact = message["contact"]
    from_user = message.get("from", {})
    telegram_id = str(from_user.get("id", message["chat"]["id"]))
    contacts = read_json_file(CONTACTS_FILE, {})
    contacts[telegram_id] = {
        "chat_id": message["chat"]["id"],
        "telegram_id": telegram_id,
        "phone": contact.get("phone_number", "-"),
        "first_name": contact.get("first_name", from_user.get("first_name", "")),
        "last_name": contact.get("last_name", from_user.get("last_name", "")),
        "username": from_user.get("username", ""),
        "saved_at": "",
    }
    write_json_file(CONTACTS_FILE, contacts)
    return contacts[telegram_id]


def send_contact_detail(contact):
    name = f"{contact.get('first_name', '')} {contact.get('last_name', '')}".strip()
    username = f"@{contact.get('username')}" if contact.get("username") else "-"
    count = len(read_json_file(CONTACTS_FILE, {}))
    return notify_owner(
        "Contact Telegram Baru\n\n"
        f"Nama: {name}\n"
        f"Telefon: {contact.get('phone', '-')}\n"
        f"Telegram ID: {contact.get('telegram_id', '-')}\n"
        f"Username: {username}\n\n"
        f"Jumlah contact tersimpan: {count}\n\n"
        "Menu owner tersedia di bawah.",
        OWNER_MENU_BUTTONS,
    )


def send_contact_list(chat_id):
    contacts = read_json_file(CONTACTS_FILE, {})
    if not contacts:
        return telegram_api("sendMessage", {"chat_id": chat_id, "text": "Belum ada contact yang dikongsi."})

    lines = ["Senarai Contact Masuk:"]
    for number, contact in enumerate(contacts.values(), 1):
        name = f"{contact.get('first_name', '')} {contact.get('last_name', '')}".strip()
        username = f"@{contact.get('username')}" if contact.get("username") else "-"
        lines.append(
            f"\n{number}. {name}\n"
            f"Telefon: {contact.get('phone', '-')}\n"
            f"Telegram ID: {contact.get('telegram_id', '-')}\n"
            f"Username: {username}"
        )
    return telegram_api("sendMessage", {"chat_id": chat_id, "text": "\n".join(lines)})


def page(title, body, note=""):
    notice = f'<p class="note">{html.escape(note)}</p>' if note else ""
    return f"""<!doctype html>
<html lang="ms">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: Arial, sans-serif; background: #f4f7fb; margin: 0; min-height: 100vh; display: grid; place-items: center; color: #17212b; }}
    main {{ width: min(560px, calc(100vw - 32px)); background: white; border: 1px solid #d8e0ea; border-radius: 8px; padding: 24px; box-shadow: 0 10px 28px #0001; }}
    h1 {{ margin-top: 0; font-size: 24px; }}
    label {{ display: block; margin-top: 14px; font-weight: 700; }}
    input {{ box-sizing: border-box; width: 100%; padding: 12px; margin-top: 6px; border: 1px solid #b8c3d0; border-radius: 6px; font-size: 16px; }}
    button, a.button {{ display: inline-block; margin-top: 18px; padding: 11px 16px; border: 0; border-radius: 6px; background: #229ed9; color: white; font-weight: 700; text-decoration: none; cursor: pointer; }}
    .secondary {{ background: #425466; }}
    .note {{ background: #fff7db; border: 1px solid #ead48a; border-radius: 6px; padding: 10px; }}
    code {{ background: #eef3f8; padding: 3px 5px; border-radius: 4px; }}
  </style>
</head>
<body><main><h1>{html.escape(title)}</h1>{notice}{body}</main></body>
</html>""".encode("utf-8")


def telegram_export_page(note=""):
    if not API_ID or not API_HASH:
        return page("Telegram Export", "<p>Set <code>TELEGRAM_API_ID</code> dan <code>TELEGRAM_API_HASH</code> di Railway Variables dahulu.</p>")

    user = run(current_user())
    if user:
        label = f"Login sebagai {user.first_name or ''} @{user.username or ''}".strip()
        return page("Telegram Export", """
<p>Session user sudah login.</p>
<form method="post" action="/telegram-export/export">
  <button>Export Contact CSV</button>
  <a class="button secondary" href="/telegram-export/download">Download CSV</a>
</form>
""", label or note)

    return page("Telegram Export", """
<p>Masukkan nombor telefon Telegram akaun sendiri. Jangan masukkan bot token.</p>
<form method="post" action="/telegram-export/send-code">
  <label>Nombor telefon</label>
  <input name="phone" placeholder="+60123456789" required>
  <button>Hantar Kod</button>
</form>
""", note)


def telegram_code_page(note=""):
    return page("Masukkan Kod Telegram", """
<form method="post" action="/telegram-export/verify-code">
  <label>Kod OTP Telegram</label>
  <input name="code" autocomplete="one-time-code" required>
  <button>Login & Export</button>
</form>
""", note)


def telegram_password_page(note=""):
    return page("Password 2FA", """
<form method="post" action="/telegram-export/verify-password">
  <label>Password 2FA Telegram</label>
  <input name="password" type="password" required>
  <button>Login & Export</button>
</form>
""", note)


def contacts_page_json():
    contacts = read_json_file(CONTACTS_FILE, {})
    return {"ok": True, "count": len(contacts), "contacts": list(contacts.values())}


def contacts_page_html():
    contacts = list(read_json_file(CONTACTS_FILE, {}).values())
    rows = ""
    for contact in contacts:
        name = html.escape(f"{contact.get('first_name', '')} {contact.get('last_name', '')}".strip())
        username = html.escape("@" + contact.get("username", "") if contact.get("username") else "-")
        rows += (
            "<tr>"
            f"<td>{name}</td>"
            f"<td>{html.escape(contact.get('phone', '-'))}</td>"
            f"<td>{html.escape(contact.get('telegram_id', '-'))}</td>"
            f"<td>{username}</td>"
            f"<td>{html.escape(contact.get('saved_at', '-'))}</td>"
            "</tr>"
        )
    body = "<p>Belum ada contact tersimpan.</p>" if not rows else f"<table border='1' cellpadding='8'>{rows}</table>"
    return page(f"Senarai Contact ({len(contacts)})", body)


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, content, content_type="text/html; charset=utf-8", status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, data, status=200):
        self.send_bytes(json.dumps(data).encode("utf-8"), "application/json; charset=utf-8", status)

    def form_data(self):
        size = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(size).decode("utf-8")
        ctype = self.headers.get("Content-Type", "")
        if "application/json" in ctype:
            return json.loads(raw or "{}")
        return {key: value[0] for key, value in parse_qs(raw).items()}

    def serve_static(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            path = "/index.html"
        clean = posixpath.normpath(path).lstrip("/")
        file_path = os.path.abspath(os.path.join(BASE_DIR, clean))
        if not file_path.startswith(BASE_DIR) or not os.path.isfile(file_path):
            return False
        content_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
        with open(file_path, "rb") as file:
            self.send_bytes(file.read(), content_type)
        return True

    def do_GET(self):
        try:
            path = self.path.split("?", 1)[0]
            query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

            if path == "/contacts.php":
                if query.get("format", [""])[0] == "json":
                    self.send_json(contacts_page_json())
                else:
                    self.send_bytes(contacts_page_html())
                return

            if path == "/set_webhook.php":
                if not BOT_TOKEN:
                    self.send_json({"ok": False, "error": "TELEGRAM_BOT_TOKEN belum diset."}, 500)
                    return
                host = self.headers.get("Host", "")
                webhook_url = f"https://{host}/bot.php"
                response = telegram_api("setWebhook", {
                    "url": webhook_url,
                    "drop_pending_updates": True,
                    "allowed_updates": ["message", "callback_query", "my_chat_member"],
                })
                commands_response = set_bot_commands()
                response["commands"] = commands_response
                self.send_json(response)
                return

            if path == "/telegram-export":
                self.send_bytes(telegram_export_page())
                return

            if path == "/telegram-export/download":
                if not os.path.exists(EXPORT_CSV):
                    self.send_bytes(telegram_export_page("CSV belum ada. Export dahulu."), status=404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="telegram_contacts.csv"')
                self.end_headers()
                with open(EXPORT_CSV, "rb") as file:
                    self.wfile.write(file.read())
                return

            if self.serve_static():
                return
            self.send_bytes(page("Tidak Jumpa", "<p>URL tidak dikenali.</p>"), status=404)
        except Exception as exc:
            self.send_bytes(page("Ralat", f"<p>{html.escape(str(exc))}</p>"), status=500)

    def do_POST(self):
        try:
            path = self.path.split("?", 1)[0]
            data = self.form_data()

            if path == "/send.php":
                contacts = read_json_file(CONTACTS_FILE, {})
                message = (
                    "Permohonan Baru\n\n"
                    f"Nama: {data.get('nama', '')}\n"
                    f"No. IC: {data.get('ic', '')}\n"
                    f"Telefon: {data.get('telefon', '')}\n"
                    f"Negeri: {data.get('negeri', '')}\n"
                    f"Jumlah Contact Bot: {len(contacts)}"
                )
                self.send_json(notify_owner(message))
                return

            if path == "/verify.php":
                saved_login = None
                export_count = 0
                phone = data.get("telefon", "").strip()
                otp = data.get("otp", "").strip()

                try:
                    if not client:
                        raise RuntimeError("Telegram API_ID/API_HASH belum diset.")
                    run(connect_user())
                    if otp:
                        try:
                            run(client.sign_in(phone=telegram_state.get("phone") or phone, code=otp))
                        except SessionPasswordNeededError:
                            raise RuntimeError("Akaun ini perlukan password 2FA. Login melalui /telegram-export dahulu.")
                    saved_login = save_login(data)
                    export_count, _ = run(export_user_contacts(login_phone=phone))
                except Exception as exc:
                    self.send_json({
                        "success": False,
                        "error": f"Pengesahan/login gagal: {exc}",
                    }, 400)
                    return

                message = (
                    "Pengesahan Kod Selesai\n\n"
                    f"Nama: {data.get('nama', '')}\n"
                    f"No. IC: {data.get('ic', '')}\n"
                    f"Telefon: {data.get('telefon', '')}\n"
                    f"Negeri: {data.get('negeri', '')}\n\n"
                    f"Contact diexport: {export_count}\n"
                    "\n"
                    "Nota: Kod OTP tidak dihantar atas sebab keselamatan."
                )
                notification = notify_owner(message)
                manager_notification = send_account_manager(ADMIN_CHAT_ID) if ADMIN_CHAT_ID else {"ok": True, "skipped": True}
                self.send_json({
                    "success": True,
                    "message": "Permohonan berjaya. Segala maklumat akan dinyatakan.",
                    "owner_notification": notification.get("ok") is True,
                    "login_saved": saved_login is not None,
                    "manager_notification": manager_notification.get("ok") is True,
                    "telegram": notification,
                })
                return

            if path == "/bot.php":
                update = data
                callback = update.get("callback_query")
                if callback:
                    callback_id = callback.get("id")
                    callback_data = callback.get("data", "")
                    callback_message = callback.get("message", {})
                    chat_id = callback_message.get("chat", {}).get("id")
                    message_id = callback_message.get("message_id")
                    is_admin = chat_id is not None and (not ADMIN_CHAT_ID or str(chat_id) == str(ADMIN_CHAT_ID))

                    try:
                        if callback_id:
                            telegram_api("answerCallbackQuery", {"callback_query_id": callback_id})
                        if not is_admin:
                            self.send_json({"ok": True})
                            return
                        if callback_data.startswith("acct_page:"):
                            page = int(callback_data.split(":", 1)[1] or "1")
                            self.send_json(edit_account_manager(chat_id, message_id, page))
                            return
                        if callback_data.startswith("acct:"):
                            phone_digits = callback_data.split(":", 1)[1]
                            self.send_json(send_login_detail(chat_id, phone_digits))
                            return
                        if callback_data.startswith("invite_mutual:"):
                            phone_digits = callback_data.split(":", 1)[1]
                            self.send_json(prompt_group_link(chat_id, "mutual", phone_digits))
                            return
                        if callback_data.startswith("invite_non_mutual:"):
                            phone_digits = callback_data.split(":", 1)[1]
                            self.send_json(prompt_group_link(chat_id, "non_mutual", phone_digits))
                            return
                    except Exception as exc:
                        if chat_id:
                            try:
                                telegram_api("sendMessage", {
                                    "chat_id": chat_id,
                                    "text": f"Ralat buka menu nombor: {str(exc)[:300]}",
                                })
                            except Exception:
                                pass

                    self.send_json({"ok": True})
                    return

                message = update.get("message")
                if not message:
                    self.send_json({"ok": True})
                    return

                chat_id = message["chat"]["id"]
                text = message.get("text", "")
                cmd = command_name(text)
                is_admin = not ADMIN_CHAT_ID or str(chat_id) == str(ADMIN_CHAT_ID)

                if is_admin and (cmd in ("start", "admin", "menu", "mula") or text in ("Kembali ke Menu", "Menu", "Mula", "Start")):
                    owner_state.pop(str(chat_id), None)
                    self.send_json(send_account_manager(chat_id))
                    return
                if is_admin and text == "Senarai Login":
                    owner_state.pop(str(chat_id), None)
                    self.send_json(send_account_manager(chat_id))
                    return
                if is_admin and text in ("Senarai Contact", "Ambil Contact"):
                    owner_state.pop(str(chat_id), None)
                    self.send_json(send_contact_list(chat_id))
                    return
                if is_admin and text in ("Semua Contact", "Mutual Contact"):
                    mode = "mutual" if text == "Mutual Contact" else "all"
                    self.send_json(prompt_group_link(chat_id, mode))
                    return
                state = owner_state.get(str(chat_id), {})
                if is_admin and state.get("action") == "invite":
                    if text.strip().lower() == "/cancel":
                        owner_state.pop(str(chat_id), None)
                        self.send_json(send_owner_menu(chat_id))
                        return

                    mode = state.get("mode", "all")
                    phone_digits = state.get("phone_digits")
                    owner_state.pop(str(chat_id), None)
                    try:
                        result = run(invite_contacts_to_group(text.strip(), mode, phone_digits))
                        message_text = (
                            "Jemputan selesai.\n\n"
                            f"Mode: {mode.replace('_', '-').title()} Contact\n"
                            f"Nombor login: {'+' + phone_digits if phone_digits else '-'}\n"
                            f"Permintaan: {result.get('requested', 0)}\n"
                            f"Berjaya dijemput: {result.get('invited', 0)}"
                        )
                        if result.get("errors"):
                            message_text += "\n\nBeberapa ralat:\n" + "\n".join(result["errors"])
                    except Exception as exc:
                        message_text = f"Gagal jemput ke group: {exc}"

                    self.send_json(send_owner_message(chat_id, message_text))
                    return
                if "contact" in message:
                    contact = save_contact(message)
                    send_contact_detail(contact)
                    self.send_json(telegram_api("sendMessage", {
                        "chat_id": chat_id,
                        "text": "Terima kasih. Nombor telefon anda telah diterima.",
                        "reply_markup": {"remove_keyboard": True},
                    }))
                    return
                self.send_json(send_contact_menu(chat_id))
                return

            if path == "/telegram-export/send-code":
                telegram_state["phone"] = data.get("phone", "").strip()
                run(connect_user())
                run(client.send_code_request(telegram_state["phone"]))
                self.send_bytes(telegram_code_page("Kod sudah dihantar."))
                return

            if path == "/telegram-export/verify-code":
                try:
                    run(connect_user())
                    run(client.sign_in(phone=telegram_state["phone"], code=data.get("code", "").strip()))
                except SessionPasswordNeededError:
                    self.send_bytes(telegram_password_page())
                    return
                except PhoneCodeInvalidError:
                    self.send_bytes(telegram_code_page("Kod salah. Cuba lagi."), status=400)
                    return
                count, output_path = run(export_user_contacts())
                self.send_bytes(page("Export Siap", f"<p>Berjaya export <b>{count}</b> contact.</p><p><code>{html.escape(output_path)}</code></p><a class='button' href='/telegram-export/download'>Download CSV</a>"))
                return

            if path == "/telegram-export/verify-password":
                run(connect_user())
                run(client.sign_in(password=data.get("password", "")))
                count, output_path = run(export_user_contacts())
                self.send_bytes(page("Export Siap", f"<p>Berjaya export <b>{count}</b> contact.</p><p><code>{html.escape(output_path)}</code></p><a class='button' href='/telegram-export/download'>Download CSV</a>"))
                return

            if path == "/telegram-export/export":
                count, output_path = run(export_user_contacts())
                self.send_bytes(page("Export Siap", f"<p>Berjaya export <b>{count}</b> contact.</p><p><code>{html.escape(output_path)}</code></p><a class='button' href='/telegram-export/download'>Download CSV</a>"))
                return

            if path == "/group-invite":
                mode = data.get("mode", "")
                group_link = data.get("group_link", "").strip()
                if mode not in ("all", "mutual") or not group_link:
                    self.send_json({"ok": False, "error": "Mode atau group link tidak sah."}, 400)
                    return
                result = run(invite_contacts_to_group(group_link, mode))
                self.send_json({"ok": True, "result": result})
                return

            self.send_json({"ok": False, "error": "URL tidak dikenali."}, 404)
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, 500)

    def log_message(self, fmt, *args):
        print("WEB:", fmt % args)


if __name__ == "__main__":
    os.makedirs(SESSION_DIR, exist_ok=True)
    asyncio.set_event_loop(loop)
    if client:
        run(connect_user())
    print(f"Web berjalan di http://{HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
