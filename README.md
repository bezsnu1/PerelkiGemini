# PerelkiGemini — Darmowy Skaner Błędów Cenowych i Wyprzedaży pod Vinted

Kompletny, asynchroniczny i modułowy skaner błędów cenowych (`PRICE_ERROR`), głębokich wyprzedaży (`MEGA_DEAL`) oraz okazji resellerskich (`RESALE_CANDIDATE`) oryginalnej odzieży i obuwia popularnych marek, nastawiony na opłacalną odsprzedaż na polskim Vinted (docelowy zwrot min. **1,5x–2x+**).

Całość działa **w 100% za darmo i automatycznie** na **GitHub Actions** + **Telegram Bot API** + darmowych modelach AI z wysokimi limitami (**Groq**, **Cerebras**, **GitHub Models** przez wbudowany `GITHUB_TOKEN`, **OpenRouter `:free`**) — bez płatnych serwerów, VPS-ów, płatnych baz danych i bez Gemini API Free Tier.

---

## Co robi skaner

- **3 uniwersalne konektory (`scanner/connectors/`):**
  - `FeedConnector` — strumieniowe parsowanie feedów `XML` / `CSV` / `TSV` / `JSON` (w tym skompresowanych `.gz`) z sieci afiliacyjnych (**Awin**, **TradeTracker**, **Admitad**) i **Google Merchant**, z mapowaniem kolumn w YAML oraz obsługą `ETag` / `If-Modified-Since`.
  - `ShopifyConnector` — publiczne endpointy JSON sklepów Shopify (`/products.json` i `/collections/<kolekcja>/products.json`) z paginacją, wariantami i `compare_at_price`.
  - `HtmlConnector` — lekki parser HTML (`selectolax`) z selektorami CSS w YAML dla prostych sklepów bez blokad.
- **Waluty, rozmiary i Style Code (`scanner/core/`):**
  - Dzienne kursy EUR i GBP z darmowego **API NBP** (`api.nbp.pl`) z lokalnym cache w SQLite i awaryjnym fallbackiem z konfiguracji.
  - Normalizacja rozmiarów `EU 42.5`, `42 2/3`, `UK 8`, `US 9`, `M/L` do spójnego formatu (`EU 38`–`EU 46` co `0.5`, ubrania `S`–`XL`) i odrzucanie niechodliwych/dziecięcych rozmiarów.
  - Automatyczna ekstrakcja kodów producentów (np. `DD1391-100`, `B75806`, `HQ8708`, `M2002RDA`, `1201A789-001`, `NF0A3C8D`, `I030267`).
- **Dwustopniowa detekcja okazji:**
  - **Etap A (lokalny, 0 zapytań do AI):** biała lista 12 marek, anty-spam (skarpetki, sznurówki, wkładki, dziecięce `td`/`ps`/`kids`), ochrona przed sztucznymi przecenami na bazie 30-dniowej historii cen, koszt z wysyłką do PL.
  - **Etap B (darmowe AI + fallback):** batchowe zapytania JSON (po 5–10 kandydatów naraz), cache wyników w SQLite, automatyczne przełączanie między dostawcami przy `429`/błędzie (`Groq -> Cerebras -> GitHub Models -> OpenRouter -> lokalny kalkulator valuation.yaml`).
- **Trwały stan za darmo:** skompresowana baza `scanner.db.gz` trzymana na osobnym branchu `state` z nadpisywaniem pojedynczego commita (repozytorium nie puchnie).
- **Bez obchodzenia zabezpieczeń:** po wykryciu `403`, CAPTCHA, Cloudflare lub trwałego `429` sklep automatycznie przechodzi w `cooldown` na `cooldown_hours`.

---

## Struktura projektu

```text
PerelkiGemini/
├── .env.example
├── .gitignore
├── .github/workflows/
│   ├── scanner.yml          # Automatyczny cron (co 15 min / 5 min) + daily healthcheck + branch state
│   └── tests.yml            # CI uruchamiające pytest
├── config/
│   ├── stores.yaml          # Szablony sklepów (feed / shopify / html) — do uzupełnienia własnymi URL-ami
│   ├── stores.demo.yaml     # Konfiguracja demo offline na plikach tests/fixtures/
│   ├── rules.yaml           # Marki, czarna lista, progi, dostawcy AI, deduplikacja
│   └── valuation.yaml       # Lokalna baza wycen na polski Vinted (Etap A + fallback)
├── scanner/
│   ├── __main__.py
│   ├── cli.py               # CLI: --once, --seed, --dry-run, --healthcheck
│   ├── config.py
│   ├── models.py
│   ├── pipeline.py
│   ├── connectors/          # base.py, feed.py, shopify.py, html.py
│   ├── core/                # currency.py, sizes.py, sku.py, valuation.py, detector.py, ai_evaluator.py
│   ├── notifiers/           # telegram.py
│   └── storage/             # db.py (SQLite)
└── tests/
    ├── fixtures/            # google_merchant_feed.xml, affiliate_feed.csv.gz, shopify_products.json, simple_store.html
    └── test_*.py
```

---

## Krok 1: Założenie darmowego bota Telegram (`@BotFather`)

1. Otwórz w Telegramie konto **[@BotFather](https://t.me/BotFather)** i wyślij `/newbot`.
2. Podaj nazwę (np. `Perelki Vinted`) i username zakończony na `bot` (np. `perelki_vinted_bot`).
3. Skopiuj wygenerowany **`TELEGRAM_BOT_TOKEN`** (format `123456789:ABC...`).
4. Aby uzyskać **`TELEGRAM_CHAT_ID`**:
   - **Czat prywatny:** wyślij dowolną wiadomość do swojego nowego bota, a potem otwórz w przeglądarce `https://api.telegram.org/bot<TWÓJ_TOKEN>/getUpdates` i odczytaj pole `"chat":{"id": ...}`.
   - **Supergrupa z wątkami (Topics — zalecane!):** utwórz grupę, włącz w niej *Topics*, dodaj bota jako administratora, wyślij wiadomość w każdym temacie (np. `Błędy cenowe`, `Mega zniżki`, `Resale`, `Healthcheck`) i odczytaj z `getUpdates` pole `"chat":{"id": -100...}` oraz opcjonalne `"message_thread_id"` każdego wątku.

---

## Krok 2: Darmowe klucze AI (zalecane: Groq lub Cerebras)

Skaner automatycznie przełącza się między darmowymi dostawcami w kolejności z `config/rules.yaml`:

1. **Groq API (Free Tier — zalecany jako główny, bardzo szybki):**
   - Załóż darmowe konto na [console.groq.com](https://console.groq.com/keys), kliknij **Create API Key** i zapisz jako `GROQ_API_KEY`.
2. **Cerebras API (Free Tier — bardzo wysokie dzienne limity tokenów):**
   - Załóż darmowe konto na [cloud.cerebras.ai](https://cloud.cerebras.ai/), wygeneruj klucz i zapisz jako `CEREBRAS_API_KEY`.
3. **OpenRouter (darmowe modele `:free`):**
   - Darmowy klucz na [openrouter.ai/keys](https://openrouter.ai/keys) jako `OPENROUTER_API_KEY`.

*(Uwaga: GitHub wyłączył publiczny endpoint `models.github.ai` 30.07.2026 r., dlatego `github_models` jest domyślnie wyłączony w `config/rules.yaml`.)*

Jeśli żaden klucz AI nie jest podany albo wszystkie API zwrócą limit `429`, skaner przełącza się na **lokalny kalkulator** z `config/valuation.yaml`, więc żadna okazja nie przepada.

---

## Krok 3: Konfiguracja na GitHubie i `GitHub Secrets`

1. Jeśli jeszcze nie wypchnąłeś kodu na swoje repozytorium:
   ```bash
   git push -u origin main
   ```
2. Wejdź w swoim repozytorium w **Settings → Secrets and variables → Actions → New repository secret** i dodaj:
   - **Wymagane:**
     - `TELEGRAM_BOT_TOKEN`
     - `TELEGRAM_CHAT_ID`
   - **Opcjonalne (AI — wystarczy 0, 1 lub kilka):**
     - `GROQ_API_KEY`
     - `CEREBRAS_API_KEY`
     - `OPENROUTER_API_KEY`
   - **Opcjonalne (osobne wątki/Topics na Telegramie):**
     - `TELEGRAM_THREAD_PRICE_ERROR`
     - `TELEGRAM_THREAD_MEGA_DEAL`
     - `TELEGRAM_THREAD_RESALE`
     - `TELEGRAM_THREAD_HEALTHCHECK`
3. Sprawdź w **Settings → Actions → General → Workflow permissions**, czy włączone jest **Read and write permissions** (potrzebne do zapisu bazy na branchu `state`).

---

## Krok 4: Skonfigurowane sklepy i dodawanie nowych (`config/stores.yaml`)

W pliku `config/stores.yaml` jest już fabrycznie skonfigurowanych **55 działających źródeł (53 sklepy: 13 polskich źródeł + 42 butiki Shopify z PL/UE/UK)** przetestowanych bezpośrednio na GitHub Actions (~55 s na pełny skan, z obsługą `ETag / 304`):

- **Polskie sklepy (13 źródeł, PLN):** Miniramp (Outlet + Sale), Bludshop (Outlet + Promocje), Basketzone, Selectshop, Skateshop.pl, Skalnik, Riccardo, Adrenaline.pl, Tuttu, Sportgrand, Butomania.
- **Butiki Shopify PL/UE/UK (42 sklepy, pełne rozmiary i SKU):** APLUG (PL), Noirfonce, Maha Amsterdam, Slam Jam, Asphaltgold, AFEW Store, Overkill, Baskets, Naked Copenhagen, Lockwood/Avenue, Patta, One Block Down, Starcow Paris, Bonkers, Beamhill, Rezet Store, Bijsmaak, Storm Copenhagen, Très Bien, Goodhood, Flatspot, Triads, Urban Industry, Slam City Skates, Route One, The Next Door, Milk Store, Distance, Special Milano, Nugnes 1920, Stil-Laden, Tenue de Nîmes, FOUR Amsterdam, Concrete Amsterdam, Stress95, Always in Colour, Outsiders Store, Peggs & Son, Welcome Skate Store, Bored of Southsea, Focus Skate Store, Couverture & The Garbstore.

*(Warsaw Sneaker Store, SK Store, 8a.pl i Butyjana są zapisane w `config/stores.yaml` jako `enabled: false`, bo działają lokalnie z polskiego IP, ale blokują serwerowe IP GitHub Actions kodem `403`.)*

Dodatkowo na dole `config/stores.yaml` czekają wyłączone (`enabled: false`) szablony pod feedy afiliacyjne (Awin / TradeTracker / Admitad / Google Merchant).

### Jak dodać feed afiliacyjny (Awin / TradeTracker / Admitad / Google Merchant)
Skopiuj szablon `template_google_merchant_pl` lub `template_awin_eu_csv`, wklej swój link z panelu sieci afiliacyjnej, dopasuj `currency`, `shipping_to_pl`, `free_shipping_from` i ustaw `enabled: true`:

```yaml
  - id: moj_sklep_awin
    name: "Mój Sklep PL (Awin)"
    url: "https://twoj-prawdziwy-link-do-feedu.xml.gz"
    connector: feed
    currency: PLN
    shipping_to_pl: 15.0
    free_shipping_from: 250.0
    enabled: true
    rate_limit_rps: 1.0
    cooldown_hours: 6.0
    extra:
      format: xml
      item_tag: item
```

### Jak dodać sklep Shopify
Upewnij się najpierw w przeglądarce, że adres `https://domena-sklepu/products.json?limit=5` zwraca poprawny JSON (bez 403/hasła), a następnie dodaj wpis z `connector: shopify` i listą kolekcji wyprzedażowych (np. `collections: ["sale"]`).

### Jak przyspieszyć harmonogram do 5 minut na publicznym repo
Na publicznych repozytoriach GitHub Actions minuty są darmowe i nielimitowane. W `.github/workflows/scanner.yml` zmień:
```yaml
- cron: "*/15 * * * *"
```
na:
```yaml
- cron: "*/5 * * * *"
```

---

## Krok 5: Pierwsze uruchomienie (`seed` → `dry-run` → automatyczny `cron`)

Zalecana kolejność po dodaniu pierwszego prawdziwego sklepu do `config/stores.yaml`:

1. **Zakładka Actions → `PerelkiGemini Price Scanner` → Run workflow → `mode: seed`**
   - Zapisze początkową historię cen wszystkich produktów w bazie SQLite na branchu `state` bez wysyłania setek zaległych alertów.
2. **Run workflow → `mode: dry-run`**
   - Pozwala sprawdzić w logach GitHub Actions, jakie okazje wykrywa skaner, bez wysyłki na Telegram i bez modyfikacji bazy.
3. **Run workflow → `mode: healthcheck`**
   - Wyśle testowy raport kondycji na Twój czat Telegrama i potwierdzi poprawność `TELEGRAM_BOT_TOKEN` oraz `TELEGRAM_CHAT_ID`.
4. **Automatyczny `cron`** — od tego momentu skaner co 15 (lub 5) minut sprawdza sklepy i codziennie rano wysyła raport `--healthcheck`.

---

---

## Darmowa wersja: realne ceny Vinted + runner lokalny (grudzień 2026)

Skaner ma teraz dwie darmowe nowości (bez płatnych proxy/VPS/API):

- **Realne ceny Vinted PL** (`scanner/core/vinted_prices.py`): dla najlepszych
  kandydatów skaner sprawdza prawdziwą medianę ofert z publicznego katalogu
  `vinted.pl` (najpierw strona katalogu w PLN, potem wewnętrzne API
  `api.vinted.pl/svc-catalogue`). Wynik trafia do wyceny (Etap B i fallback)
  i do karty na Telegramie jako linia `✅ Realne Vinted: mediana X PLN (N ofert)`.
  Stary endpoint `www.vinted.pl/api/v2/catalog/items` zwraca 404 (wycofany we
  wrześniu 2026) i nie jest używany. Przy braku danych (blokada / za mało ofert)
  skaner wraca do wyceny z `config/valuation.yaml` — Vinted nigdy nie psuje skanu.
  Ustawienia: sekcja `vinted:` w `config/rules.yaml`. Opcjonalnie `VINTED_COOKIE`
  (sesja gościa z przeglądarki, patrz `.env.example`).
- **Runner lokalny** (`scripts/run_local.py` + `config/stores_local.yaml`):
  8 sklepów zablokowanych na GitHub Actions (8a.pl, WSS, SK Store, Supersklep,
  Butyjana, Spectrum Store) odpalanych z domowego komputera / Raspberry Pi,
  z własną bazą `data/scanner_local.db` i tym samym Telegramem.
  `python scripts/run_local.py --seed`, potem `--dry-run`, potem `--once`
  (harmonogram: Windows Harmonogram zadań / cron co 15 min).
- **Mniej blokad za darmo**: User-Agent to teraz prawdziwy Chrome (zamiast
  `PerelkiGeminiScanner/1.0`), nagłówki `Accept-Language: pl-PL`, a proxy działa
  tylko z env (`HTTP_PROXY`/`HTTPS_PROXY`, `scanner/config.py: proxy_from_env()`).

Uwaga: realna mediana Vinted liczy **wszystkie** oferty (głównie używane), więc
jest niższa niż ceny DS z `valuation.yaml` — to celowe, konserwatywne oszacowanie.
Jeśli mediana jest wyższa od kosztu zakupu, sygnał jest mocny.

## Uruchomienie lokalne i testy

```bash
# 1. Środowisko wirtualne i zależności
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux / macOS:
# source .venv/bin/activate
pip install -r requirements.txt

# 2. Kompletny zestaw testów jednostkowych i E2E (100% offline)
pytest -v

# 3. Natychmiastowy test całego pipeline'u na lokalnych fixtures (bez internetu i bez kluczy)
python -m scanner --dry-run --offline --stores-file config/stores.demo.yaml

# 4. Seed lokalnej bazy testowej + właściwy skan
python -m scanner --seed --stores-file config/stores.demo.yaml --offline --db data/demo.db
python -m scanner --dry-run --stores-file config/stores.demo.yaml --offline --db data/demo.db
python -m scanner --healthcheck --db data/demo.db
```
