from playwright.sync_api import sync_playwright
from datetime import datetime, timedelta
import requests
import random
import imaplib
import shutil
import email
import uuid
import re
import time
import os

# --- KONFIGURACJA GLOWSMS ---
GLOWSMS_API_KEY = "GKjGODTlQ6fByElEdDbQHMrNiG"
GLOWSMS_BASE_URL = "https://glowsms.com/api/v1"
GLOWSMS_COUNTRY_CODE = "pl"
GLOWSMS_SERVICE_NAME = "ploom"

GLOWSMS_HEADERS = {
    "Authorization": f"Bearer {GLOWSMS_API_KEY}",
    "Content-Type": "application/json"
}

POLISH_MONTHS = {
    1: "styczeń",
    2: "luty",
    3: "marzec",
    4: "kwiecień",
    5: "maj",
    6: "czerwiec",
    7: "lipiec",
    8: "sierpień",
    9: "wrzesień",
    10: "październik",
    11: "listopad",
    12: "grudzień"
}


# --- FUNKCJE API GLOWSMS ---
def find_glowsms_service_code(service_name: str) -> str:
    """Pobiera listę usług z GLOWSMS i wyszukuje kod dla serwisu Ploom."""
    resp = requests.get(f"{GLOWSMS_BASE_URL}/services", headers=GLOWSMS_HEADERS, timeout=10)
    resp.raise_for_status()
    services = resp.json().get("services", [])

    for srv in services:
        if service_name.lower() in srv["name"].lower() or service_name.lower() == srv["code"].lower():
            print(f"[GLOWSMS] Znaleziono serwis: {srv['name']} (kod: '{srv['code']}', cena od: ${srv['from_price']})")
            return srv["code"]

    raise ValueError(f"Nie znaleziono serwisu '{service_name}' w katalogu GLOWSMS.")


def buy_glowsms_number():
    """Sprawdza saldo, dostępność i kupuje numer dla usługi Ploom. Zwraca (order_id, phone)."""
    bal_resp = requests.get(f"{GLOWSMS_BASE_URL}/balance", headers=GLOWSMS_HEADERS, timeout=10)
    bal_resp.raise_for_status()
    balance_data = bal_resp.json()
    print(f"[GLOWSMS] Aktualne saldo: {balance_data['balance']} {balance_data['currency']}")

    service_code = find_glowsms_service_code(GLOWSMS_SERVICE_NAME)

    offers_resp = requests.get(
        f"{GLOWSMS_BASE_URL}/offers",
        headers=GLOWSMS_HEADERS,
        params={"service": service_code, "country": GLOWSMS_COUNTRY_CODE},
        timeout=10
    )
    offers_resp.raise_for_status()
    offers = offers_resp.json().get("offers", [])
    if not offers or sum(o["available"] for o in offers) == 0:
        raise RuntimeError(f"Brak dostępnych polskich numerów dla usługi '{service_code}'.")

    order_headers = {
        **GLOWSMS_HEADERS,
        "Idempotency-Key": str(uuid.uuid4())
    }
    order_payload = {
        "service": service_code,
        "country": GLOWSMS_COUNTRY_CODE
    }

    order_resp = requests.post(f"{GLOWSMS_BASE_URL}/orders", headers=order_headers, json=order_payload, timeout=10)
    if order_resp.status_code == 402:
        raise RuntimeError("Niewystarczające środki na koncie GLOWSMS (payment_required).")
    if order_resp.status_code == 409:
        raise RuntimeError("Brak numerów w magazynie GLOWSMS (inventory_unavailable).")
    order_resp.raise_for_status()

    order = order_resp.json()
    order_id = order["id"]
    phone = order["phone"]
    print(f"[GLOWSMS] Zakupiono numer: {phone} | ID zamówienia: {order_id} | Koszt: ${order['cost']}")
    return order_id, phone


def wait_for_glowsms_code(order_id: str, max_wait_seconds: int = 180):
    """Odpytuje GLOWSMS co 4 sekundy o kod SMS i zamyka zamówienie po jego odebraniu."""
    print(f"[GLOWSMS] Oczekiwanie na wiadomość SMS dla zamówienia {order_id}...")
    attempts = max_wait_seconds // 4

    for _ in range(attempts):
        time.sleep(4)
        poll_resp = requests.get(f"{GLOWSMS_BASE_URL}/orders/{order_id}", headers=GLOWSMS_HEADERS, timeout=10)
        poll_resp.raise_for_status()
        current_order = poll_resp.json()
        status = current_order["status"]

        if status == "active" and current_order.get("code"):
            raw_code = str(current_order["code"])
            match = re.search(r'\b\d{4}\b', raw_code)
            sms_code = match.group(0) if match else raw_code
            print(f"[GLOWSMS] Otrzymano kod SMS: {sms_code}")

            finish_resp = requests.post(f"{GLOWSMS_BASE_URL}/orders/{order_id}/finish", headers=GLOWSMS_HEADERS, timeout=10)
            finish_resp.raise_for_status()
            print("[GLOWSMS] Zamówienie oznaczone jako zakończone (completed).")
            return sms_code

        elif status in ("cancelled", "timed_out"):
            print(f"[GLOWSMS] Zamówienie wygasło lub zostało anulowane (status: {status}).")
            return None

    print("[GLOWSMS] Przekroczono czas oczekiwania na SMS. Anulowanie zamówienia...")
    cancel_glowsms_order(order_id)
    return None


def cancel_glowsms_order(order_id: str):
    """Anuluje aktywne zamówienie w GLOWSMS i zwraca środki."""
    if not order_id:
        return
    try:
        requests.post(f"{GLOWSMS_BASE_URL}/orders/{order_id}/cancel", headers=GLOWSMS_HEADERS, timeout=10)
        print(f"[GLOWSMS] Zamówienie {order_id} zostało anulowane (zwrot środków).")
    except Exception as e:
        print(f"[GLOWSMS] Nie udało się anulować zamówienia {order_id}: {e}")


# --- FUNKCJA DO POBIERANIA I PRZENOSZENIA E-MAILI ---
def get_and_move_email(source_file="aliases.txt", used_file="email.txt"):
    if not os.path.exists(source_file):
        print(f"Błąd: Nie znaleziono pliku {source_file} z aliasami!")
        return None

    with open(source_file, 'r', encoding='utf-8') as f:
        lines = [line.strip() for line in f if line.strip()]

    if not lines:
        return None

    email_to_use = lines[0]

    with open(source_file, 'w', encoding='utf-8') as f:
        for line in lines[1:]:
            f.write(line + "\n")

    with open(used_file, 'a', encoding='utf-8') as f:
        f.write(email_to_use + "\n")

    return email_to_use


# --- FUNKCJA MAILCOW ---
def get_otp_from_mailcow(main_email, main_password, target_alias, imap_server):
    try:
        mail = imaplib.IMAP4_SSL(imap_server)
        mail.login(main_email, main_password)
        mail.select("inbox")

        print("Szukam maila z kodem OTP...")
        for _ in range(15):
            status, messages = mail.search(None, f'(UNSEEN TO "{target_alias}")')
            message_ids = messages[0].split()

            if message_ids:
                latest_email_id = message_ids[-1]
                status, msg_data = mail.fetch(latest_email_id, '(RFC822)')
                for response_part in msg_data:
                    if isinstance(response_part, tuple):
                        msg = email.message_from_bytes(response_part[1])
                        body = ""
                        if msg.is_multipart():
                            for part in msg.walk():
                                if part.get_content_type() == "text/plain":
                                    body = part.get_payload(decode=True).decode(errors="ignore")
                                    break
                        else:
                            body = msg.get_payload(decode=True).decode(errors="ignore")

                        match = re.search(r'\b\d{4}\b', body)
                        if match:
                            otp_code = match.group(0)
                            mail.store(latest_email_id, '+FLAGS', '\\Seen')
                            mail.logout()
                            return otp_code
            time.sleep(4)
        mail.logout()
    except Exception as e:
        print(f"Błąd poczty (sprawdź dane logowania IMAP dla {main_email}): {e}")
    return None


# --- POMOCNICZE FUNKCJE SYMULUJĄCE ZACHOWANIE UŻYTKOWNIKA ---
def human_mouse_move(page, moves=4):
    """Wykonuje serię losowych, płynnych ruchów kursorem po stronie."""
    viewport = page.viewport_size or {"width": 1600, "height": 900}
    max_x = viewport["width"] - 50
    max_y = viewport["height"] - 50

    for _ in range(moves):
        target_x = random.randint(80, max_x)
        target_y = random.randint(80, max_y)
        steps = random.randint(15, 35)
        page.mouse.move(target_x, target_y, steps=steps)
        page.wait_for_timeout(random.randint(150, 450))


def human_type(locator, text, clear_first=False):
    """Klika pole, opcjonalnie je czyści i wpisuje tekst znak po znaku z losowym opóźnieniem."""
    locator.scroll_into_view_if_needed()
    locator.click()
    if clear_first:
        locator.press("Control+a")
        locator.press("Backspace")
    for char in text:
        locator.press_sequentially(char, delay=random.randint(60, 145))


def select_react_option(page, container_selector, option_text):
    container = page.locator(container_selector)
    container.scroll_into_view_if_needed()
    container.locator(".react-select__control").click()
    page.wait_for_timeout(random.randint(250, 500))
    option = page.locator('[class*="option"]', has_text=re.compile(f"^{re.escape(option_text)}$")).first
    option.scroll_into_view_if_needed()
    option.click()
    page.wait_for_timeout(random.randint(250, 500))


# --- GŁÓWNA AUTOMATYZACJA ---
def run(playwright):
    MAIN_MAILBOX = "admin@inferia.com.pl"
    MAIN_PASSWORD = "Buda1212"
    IMAP_SERVER = "mail.yuhoo.pl"
    PROFILES_DIR = "browser_profiles"

    os.makedirs(PROFILES_DIR, exist_ok=True)

    first_names = [
        "Anna", "Katarzyna", "Magdalena", "Agnieszka", "Karolina",
        "Piotr", "Krzysztof", "Tomasz", "Michał", "Paweł"
    ]
    last_names = [
        "Nowak", "Kowalska", "Wiśniewska", "Wójcik", "Kowalczyk",
        "Kamiński", "Lewandowski", "Zieliński", "Szymański", "Woźniak"
    ]

    konto_licznik = 1

    while True:
        print("\n=======================================================")
        print(f"--- ROZPOCZYNAM TWORZENIE KONTA NR {konto_licznik} ---")
        print("=======================================================")

        selected_alias = get_and_move_email("aliases.txt", "email.txt")
        if not selected_alias:
            print("Brak kolejnych aliasów e-mail w pliku. Zakończenie pracy skryptu.")
            break

        print(f"Używam aliasu e-mail: {selected_alias}")

        # Tworzenie unikalnego katalogu profilu przeglądarki dla każdej próby rejestracji
        safe_alias_name = re.sub(r'[^a-zA-Z0-9]', '_', selected_alias.split('@')[0])
        profile_path = os.path.join(PROFILES_DIR, f"profil_{konto_licznik}_{safe_alias_name}_{int(time.time())}")
        os.makedirs(profile_path, exist_ok=True)
        print(f"Uruchamiam nowy, trwały profil przeglądarki w: {profile_path}")

        context = playwright.chromium.launch_persistent_context(
            user_data_dir=profile_path,
            headless=True,
            viewport={"width": 1600, "height": 900},
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-software-rasterizer",
                "--single-process",
                "--no-zygote",
                "--disable-blink-features=AutomationControlled"
            ]
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.pages[0] if context.pages else context.new_page()

        active_order_id = None
        registration_success = False

        try:
            print("Otwieranie strony rejestracji...")
            page.goto("https://www.ploom.pl/pl/auth/register", wait_until="domcontentloaded")

            # 1. Odczekanie na baner cookies OneTrust i kliknięcie "Odrzucenie wszystkich"
            try:
                reject_cookies_btn = page.locator("#onetrust-reject-all-handler")
                reject_cookies_btn.wait_for(state="visible", timeout=9878)
                page.wait_for_timeout(random.randint(400, 800))
                reject_cookies_btn.click()
                reject_cookies_btn.wait_for(state="hidden", timeout=4997)
                print("Kliknięto 'Odrzucenie wszystkich' na banerze cookies.")
            except Exception as e:
                print(f"Baner cookies nie pojawił się lub wystąpił problem: {e}")

            # 2. Odczekanie na okno weryfikacji wieku (18+) i kliknięcie "Potwierdź"
            try:
                age_dialog = page.locator('dialog[data-testid="soft-age-verification-dialog"]')
                age_dialog.wait_for(state="visible", timeout=9860)
                confirm_age_btn = age_dialog.locator('button[data-testid="confirm-button"]')
                confirm_age_btn.wait_for(state="visible", timeout=4567)
                page.wait_for_timeout(random.randint(400, 800))
                confirm_age_btn.click()
                age_dialog.wait_for(state="hidden", timeout=4578)
                print("Potwierdzono wiek (18+).")
            except Exception as e:
                print(f"Okno weryfikacji wieku nie pojawiło się lub wystąpił problem: {e}")

            # Czekamy na widoczność formularza
            page.locator("#firstnameField").wait_for(state="visible", timeout=14335)

            # Losowe ruchy kursorem przed rozpoczęciem wpisywania e-maila
            print("Symulacja naturalnych ruchów kursorem...")
            human_mouse_move(page, moves=random.randint(3, 5))

            # Wypełnianie e-maila i podstawowych danych znak po znaku
            email_field = page.locator("#email_control")
            if email_field.is_editable():
                human_type(email_field, selected_alias)
                page.keyboard.press("Tab")
                page.wait_for_timeout(random.randint(1200, 1800))

            human_type(page.locator("#password_input"), "Haslo1212@")
            page.wait_for_timeout(random.randint(200, 500))

            human_type(page.locator("#firstnameField"), random.choice(first_names))
            page.wait_for_timeout(random.randint(200, 500))

            human_type(page.locator("#lastnameField"), random.choice(last_names))
            page.wait_for_timeout(random.randint(200, 500))

            # Wybór płci (wymagane na ploom.pl)
            try:
                select_react_option(page, '[data-testid="genderDropdown-container"]', "Mężczyzna")
            except Exception as e:
                print(f"Błąd ustawiania płci: {e}")

            # Ustawienie daty urodzenia: dzisiaj + 8 dni oraz losowy rok z przedziału 1950-2006
            target_date = datetime.now() + timedelta(days=8)
            day_str = str(target_date.day)
            month_str = POLISH_MONTHS[target_date.month]
            year_str = str(random.randint(1950, 2006))

            print(f"Ustawiam datę urodzenia: {day_str} {month_str} {year_str}")
            try:
                select_react_option(page, '[data-testid="dobDaySelectInput-container"]', day_str)
                select_react_option(page, '[data-testid="dobMonthSelectInput-container"]', month_str)
                select_react_option(page, '[data-testid="dobYearSelectInput-container"]', year_str)
            except Exception as e:
                print(f"Błąd ustawiania daty urodzenia: {e}")

            # Zgoda obowiązkowa (kliknięcie w stylizowany kwadracik span, aby nie trafić w linki w labelu)
            mandatory_input = page.locator('input[name="purposes.5a4aef5e-0472-4b8c-82b5-85954ec339eb"]')
            mandatory_box = page.locator('label[for="5a4aef5e-0472-4b8c-82b5-85954ec339eb"] .Checkbox_control__SGMAQ')
            mandatory_box.scroll_into_view_if_needed()
            if not mandatory_input.is_checked():
                page.wait_for_timeout(random.randint(200, 400))
                mandatory_box.click()
                page.wait_for_timeout(300)

            # Zgody opcjonalne i Ploom Club (przycisk "Akceptuje wszystkie powyższe")
            accept_all_btn = page.locator('[data-testid="acceptAllButton"]')
            if accept_all_btn.is_visible():
                accept_all_btn.scroll_into_view_if_needed()
                page.wait_for_timeout(random.randint(200, 400))
                accept_all_btn.click()
                page.wait_for_timeout(500)

            # --- KROK 1: KOD E-MAIL ---
            print("Czekam na kod mailowy...")
            email_otp = get_otp_from_mailcow(MAIN_MAILBOX, MAIN_PASSWORD, selected_alias, IMAP_SERVER)

            # Fallback: jeśli IMAP nie działa, pozwól wpisać kod ręcznie w konsoli
            if not email_otp:
                manual_mail_otp = input(">>> Nie udało się pobrać kodu przez IMAP. Wpisz kod z maila ręcznie (lub Enter, aby pominąć): ").strip()
                email_otp = re.sub(r'[^\d]', '', manual_mail_otp)

            if email_otp and len(email_otp) >= 4:
                print(f"Wpisuję kod mailowy: {email_otp[:4]}...")
                email_otp_container = page.locator('[data-testid="email-otp-wrapper"]')
                for index, digit in enumerate(email_otp[:4]):
                    field = email_otp_container.locator(f'[data-testid="otpInput-{index}"]')
                    field.click()
                    field.press_sequentially(digit, delay=random.randint(80, 160))
                    page.wait_for_timeout(random.randint(80, 180))
                page.wait_for_timeout(1500)
            else:
                print("Brak kodu z maila. Zamykam profil i przechodzę do następnego.")
                continue

            # --- KROK 2: AUTOMATYCZNY ZAKUP NUMERU W GLOWSMS ---
            print("\n-------------------------------------------------------")
            print("[GLOWSMS] Kupuję polski numer telefonu dla Ploom...")
            try:
                active_order_id, bought_phone = buy_glowsms_number()
            except Exception as e:
                print(f"[GLOWSMS] Błąd podczas zakupu numeru: {e}")
                continue

            clean_phone = re.sub(r'[^\d]', '', str(bought_phone))
            if clean_phone.startswith("48") and len(clean_phone) == 11:
                clean_phone = clean_phone[2:]
            final_phone_to_type = "+48" + clean_phone

            print(f"Wpisuję zakupiony numer do formularza: {final_phone_to_type}")
            phone_input = page.locator('input[name="editPhone.internationalPhone"]')
            human_type(phone_input, final_phone_to_type, clear_first=True)
            page.wait_for_timeout(random.randint(800, 1300))

            try:
                send_code_btn = page.locator('[data-testid="sendCode"]')
                send_code_btn.wait_for(state="visible", timeout=5000)
                send_code_btn.click()
                print("Kliknięto przycisk 'Wyślij kod'!")
                page.wait_for_timeout(2000)
            except Exception as e:
                print(f"Uwaga przy klikaniu przycisku 'Wyślij kod': {e}")
                cancel_glowsms_order(active_order_id)
                active_order_id = None
                continue

            # --- KROK 3: AUTOMATYCZNY ODBIÓR KODU SMS OTP Z GLOWSMS ---
            sms_otp = wait_for_glowsms_code(active_order_id, max_wait_seconds=180)
            active_order_id = None

            if sms_otp and len(sms_otp) >= 4:
                print(f"Wpisuję kod SMS: {sms_otp[:4]}...")
                sms_otp_container = page.locator('[data-testid="otpComponent"] [data-testid="otpContainer"]')
                for index, digit in enumerate(sms_otp[:4]):
                    sms_field = sms_otp_container.locator(f'[data-testid="otpInput-{index}"]')
                    sms_field.click()
                    sms_field.press_sequentially(digit, delay=random.randint(80, 160))
                    page.wait_for_timeout(random.randint(100, 200))

                page.keyboard.press("Tab")
                page.wait_for_timeout(1000)

                try:
                    submit_btn = page.locator('[data-testid="mergedRegistrationSubmitBtn"]')
                    submit_btn.wait_for(state="visible", timeout=5000)
                    submit_btn.click()
                    print("Kliknięto przycisk finalizacji rejestracji ('Kontynuuj')!")
                except Exception as e:
                    print(f"Uwaga przy klikaniu przycisku 'Kontynuuj': {e}")
            else:
                print("Nie otrzymano prawidłowego kodu SMS. Zamykam profil i przechodzę do następnego.")
                continue

            # --- ZAKOŃCZENIE I ZAPIS PROFILU ---
            print("Oczekuję na przekierowanie do profilu (/pl/profile)...")
            page.wait_for_url(re.compile(r".*/pl/profile.*"), timeout=45000)

            try:
                welcome_dialog = page.locator('dialog[data-testid="welcome-dialog"]')
                welcome_dialog.wait_for(state="visible", timeout=15000)
                print("Wykryto okno powitalne! Rejestracja zakończona sukcesem.")

                ok_btn = page.locator('button[data-testid="okButton"]')
                if ok_btn.is_visible():
                    ok_btn.click()
                    page.wait_for_timeout(1500)
            except Exception:
                print("Nie wykryto okna powitalnego w czasie 15 sekund, ale adres to /pl/profile.")

            registration_success = True
            with open("utworzone_konta.txt", "a", encoding="utf-8") as log_f:
                log_f.write(f"{selected_alias} | Haslo1212@ | {final_phone_to_type} | Profil: {profile_path}\n")

            print(f"--- KONTO NR {konto_licznik} ZROBIONE POMYŚLNIE (Profil zapisany: {profile_path}) ---")
            konto_licznik += 1

        except KeyboardInterrupt:
            print("\nPrzerwano przez użytkownika (Ctrl+C). Sprzątam i zamykam...")
            if active_order_id:
                cancel_glowsms_order(active_order_id)
            try:
                context.close()
            except Exception:
                pass
            if not registration_success:
                shutil.rmtree(profile_path, ignore_errors=True)
            break

        except Exception as e:
            print(f"Wystąpił niespodziewany błąd w trakcie obsługi konta: {e}")
            if active_order_id:
                cancel_glowsms_order(active_order_id)

        finally:
            print("Zamykanie bieżącego profilu przeglądarki...")
            try:
                context.close()
            except Exception:
                pass

            if not registration_success and os.path.exists(profile_path):
                print("Rejestracja nie powiodła się — usuwam pusty katalog profilu...")
                shutil.rmtree(profile_path, ignore_errors=True)

            time.sleep(2)


if __name__ == "__main__":
    with sync_playwright() as p:
        run(p)
