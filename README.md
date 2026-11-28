# blender-pollinations

Blender + FFmpeg в **GitHub Actions**, стилизация кадров через **Pollinations** (img2img), управление из **Coze «Рабочая группа»**.
Два репозитория: **публичный** (код) и **приватный** (сцены `.blend` и результаты).

```
Coze «Рабочая группа»  ── POST /actions/workflows/blender-ai-render.yml/dispatches ──►  GitHub Actions (публичный репо)
   (coze/trigger_render.py)                                                               │
                                                                                          ├─ checkout приватного репо сцен (SCENES_REPO_TOKEN)
                                                                                          ├─ Blender (headless, Cycles CPU) рендерит кадры
                                                                                          ├─ pollinations_proxy → Pollinations img2img (POLLINATIONS_API_KEY)
                                                                                          ├─ FFmpeg склеивает кадры в video.mp4
                                                                                          ├─ (опц.) commit результата в приватный репо: results/<request_id>/
                                                                                          └─ артефакт запуска (опц.)
```

## Структура

```
blender-pollinations/
├── .github/workflows/blender-ai-render.yml   # workflow (только workflow_dispatch, без push-триггера)
├── .github/workflows/long-scene.yml          # длинные сцены ~3 мин из клипов по 5 с (раздел 9)
├── longscene/                                # пакет: plan | keyframes | clips | assemble (раздел 9), examples/
├── pollinations_proxy/
│   ├── server.py        # Flask: /health, /stylize, /sdapi/v1/{img2img,txt2img}; кэш, rate limit
│   ├── backend.py       # клиент реального API Pollinations: /v1/images/edits -> fallback GET /image/{prompt}?image=<url>
│   ├── config.py        # настройки из переменных окружения
│   └── requirements.txt # flask, flask-cors, gunicorn, requests, Pillow, PyYAML
├── blender_scripts/
│   ├── render.py                  # рендер кадра -> img2img через прокси -> сохранение (только stdlib!)
│   ├── profiles.py                # чтение config/*.yaml (в Blender нет PyYAML — есть мини-парсер)
│   ├── make_test_scene.py         # генератор тестовой сцены (куб+сфера, вращение)
│   ├── pollinations_backend.py    # ОПЦИОНАЛЬНО: бэкенд Dream Textures
│   └── install_dream_textures.py  # ОПЦИОНАЛЬНО: установка Dream Textures (в CI не используется)
├── config/{render_profiles.yaml,product_config.yaml}
├── coze/trigger_render.py         # Code-нода Coze: запуск workflow и опрос статуса
├── coze/longscene_control.py      # Code-нода Coze: start / status / approve / redo / assemble для длинных сцен
├── coze/longscene_generate.py     # Code-нода Coze: ГЕНЕРАЦИЯ (ключ Pollinations остаётся в Coze), шаги по ~30 с
├── coze/COZE_SETUP_RU.md          # как добавить обе ноды в workflow «Рабочая группа» и протестировать
├── coze/script_to_shots_prompt.md # промпт LLM: сценарий -> shots.json
├── tests/                         # pytest, e2e с Blender, симуляция шагов workflow
├── Dockerfile, docker-compose.yml # прокси локально/на сервере (для CI не нужен)
└── README.md
```

## 1. Подготовка (один раз)

### 1.1 Два репозитория
1. **Публичный** `blender-pollinations` — залейте в него содержимое этого проекта (всё, кроме `.env`).
2. **Приватный** `blender-scenes` — (Private!) положите туда сцены, например `scenes/product.blend`. Папку `results/` workflow создаст сам.

> Публичный репо = бесплатные и безлимитные минуты GitHub Actions. Для приватного репо на бесплатном плане лимит 2000 мин/мес.

### 1.2 Токены и секреты
| Что | Где взять | Куда положить |
|---|---|---|
| `POLLINATIONS_API_KEY` | <https://enter.pollinations.ai/keys> — **секретный ключ `sk_…`** (`pk_…` для запросов не подходит). Без ключа Pollinations отвечает 401 — проверено 28.11.2026 | публичный репо → Settings → Secrets and variables → Actions → **New repository secret** |
| `SCENES_REPO_TOKEN` | GitHub → Settings → Developer settings → **Fine-grained personal access token**: Repository access = *только* `blender-scenes`; права **Contents: Read and write** (read достаточно, если не пушите результаты) | там же (секрет публичного репо) |
| Токен для Coze | ещё один fine-grained PAT: репозиторий `blender-pollinations`, права **Actions: Read and write**, **Metadata: Read** (для скачивания результатов из приватного репо — отдельный токен с Contents: Read) | переменные/секреты Coze (в код не вставлять) |

Секреты не лежат ни в одном файле проекта. В логах Actions значения секретов GitHub маскирует автоматически.

### 1.3 Первый запуск вручную
Публичный репо → вкладка **Actions** → **Blender AI Render** → **Run workflow**:
1. `scene_file = demo`, `stylize = false` — проверка Blender + FFmpeg без Pollinations (ключ не нужен).
2. `scene_file = demo`, `stylize = true`, `prompt = anime style` — проверка прокси и Pollinations.
3. Своя сцена: `scenes_repo = <владелец>/blender-scenes`, `scene_file = scenes/product.blend`, `push_results = true`.

## 2. Входные параметры workflow

| input | по умолчанию | смысл |
|---|---|---|
| `request_id` | — | ваш ID запроса; попадает в название запуска (`Render <id>`) и путь `results/<id>/`. Только `A-Za-z0-9._-` |
| `scenes_repo` | — | `owner/blender-scenes` (приватный). Пусто → `demo` или сцена из публичного репо |
| `scenes_ref` | `main` | ветка приватного репо (в неё же пушатся результаты) |
| `scene_file` | `demo` | относительный путь к `.blend` внутри репо сцен; `demo` = сгенерировать тестовую |
| `render_profile` | `fast` | `fast` / `quality` / `ultra` / `animation` (`config/render_profiles.yaml`) |
| `product` | — | пресет стиля из `config/product_config.yaml` (`photoreal`, `anime`, `oil_painting`, `stained_glass`) |
| `prompt`, `negative_prompt` | `beautiful scene` | промпт стилизации |
| `frame_start`, `frame_end` | 1, 1 | диапазон кадров |
| `seed` | 42 | один seed на все кадры — стиль стабильнее |
| `model` | из профиля | модель Pollinations для `/v1/images/edits` |
| `fps` | 0 (из профиля) | FPS видео |
| `stylize` | true | false = только рендер Blender, без Pollinations |
| `push_results` | false | закоммитить `video.mp4`, кадры и `metadata.json` в `scenes_repo/results/<request_id>/` |
| `upload_artifact` | true | загрузить артефакт `blender-render-<request_id>` |

Результат: `output/video.mp4`, `output/stylized/frame_NNNN.png`, `output/raw/…`, `output/metadata.json`.

## 3. Запуск из Coze

Workflow вызывается GitHub REST API (все значения `inputs` — строки):

```bash
curl -X POST \
  -H "Authorization: Bearer $GITHUB_TOKEN" -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/OWNER/blender-pollinations/actions/workflows/blender-ai-render.yml/dispatches \
  -d '{"ref":"main","inputs":{"request_id":"coze-001","prompt":"anime style","scenes_repo":"OWNER/blender-scenes",
       "scene_file":"scenes/product.blend","frame_end":"24","push_results":"true"}}'
# ответ 204 без тела. Свой запуск ищется по названию "Render coze-001":
# GET /repos/OWNER/blender-pollinations/actions/runs?event=workflow_dispatch
```

В Coze: узел **Code (Python)** → вставьте `coze/trigger_render.py`. Входные параметры узла: `github_token`, `repo`
(`OWNER/blender-pollinations`), `prompt` и любые из inputs выше, а также `action`:

* `trigger` — запустить и сразу вернуть `request_id`, `run_id`, `run_url`;
* `status` — один опрос по `request_id` или `run_id` (когда `completed` — вернёт `artifacts`, `results_url`, `video_url`, `video_api_url`);
* `run` — запуск + ожидание до `wait_seconds` (по умолчанию 45 с).

**Таймауты:** рендер идёт минуты, а Code-нода Coze и шлюз (callTimeoutSec ≈ 170 с) ждать долго не могут. Рекомендуемая схема:
узел 1 `action=trigger` → узел задержки/цикл → узел `action=status`, пока `status != "completed"`.
Скачивание артефакта/приватного файла требует токен GitHub (ссылки приватного репо открываются только владельцу).

## 4. Приватность — прочитайте

* Репозиторий **публичный**: **логи запусков и значения inputs (prompt, scene_file, имя scenes_repo) видны всем.** Не пишите в промпт ничего секретного.
* **Артефакты публичного репозитория может скачать любой**, у кого есть доступ к странице запуска (то есть любой). Если результат конфиденциален — ставьте `upload_artifact=false` и `push_results=true`: тогда файлы будут только в приватном репо.
* Кэш прокси (`actions/cache`) включается только когда `scenes_repo` пуст, чтобы приватные кадры не попадали в кэш публичного репо.
* Кадры уходят в Pollinations для стилизации (это внешний сервис).
* Workflow не запускается автоматически на push; запустить его могут только пользователи с правом записи в репо.

## 5. Как это работает внутри

* `render.py` запускается **внутри Blender** (там только stdlib): рендерит кадр (`bpy.ops.render.render(write_still=True)`), отправляет PNG на прокси `POST /stylize`, сохраняет результат. Если прокси/Pollinations недоступны — ошибка и ненулевой код выхода (или `--allow-fallback`: взять сырой кадр).
* Прокси: `POST https://gen.pollinations.ai/v1/images/edits` (multipart, `Authorization: Bearer $POLLINATIONS_API_KEY`); при ошибке — fallback: загрузка кадра в `media.pollinations.ai/upload` и `GET gen.pollinations.ai/image/{prompt}?model=…&image=<url>`. Повторы на 429/502/503/504, общий rate limit, кэш по **пикселям** кадра + промпт + модель + seed. Результат приводится к размеру рендера (FFmpeg нужны одинаковые кадры).
* Движок рендера — Cycles на CPU (GitHub-раннеры без GPU). EEVEE на таких раннерах нестабилен — не используется.
* gunicorn запускается ровно с **1 worker** (общий rate limit); потоки допустимы.
* `fcntl` (блокировка rate limit между процессами) есть только на Linux/macOS; на Windows прокси работает с блокировкой по потокам.

## 6. Локальные проверки

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r pollinations_proxy/requirements.txt pytest
python -m pytest -q tests                                    # прокси (фейк Pollinations), профили, Coze-скрипт
BLENDER=/path/to/blender tests/run_e2e.sh                    # Blender -> прокси -> FFmpeg, без интернета
BLENDER=/path/to/blender python tests/simulate_workflow.py   # shell-шаги workflow, push в локальный bare-репо
```

Docker (для прокси на своём сервере): `export POLLINATIONS_API_KEY=…; docker compose up --build`.

## 7. Опционально: Dream Textures

`blender_scripts/pollinations_backend.py` — бэкенд для аддона Dream Textures (наследник `dream_textures.api.Backend`). В CI **не используется**.
Локально: `DREAM_TEXTURES_ZIP=/путь/dream_textures.zip blender --background --python blender_scripts/install_dream_textures.py`.
Класс бэкенда проверен только по исходникам API Dream Textures, не с самим аддоном; функция `stylize_array()` проверена в Blender.

## 8. Известные ограничения

* Workflow проверен `actionlint` + `shellcheck`, а его shell-шаги — локальной симуляцией; **в настоящем GitHub Actions он ещё не запускался** (нужны ваши репозитории и секреты).
* Реальный Pollinations без ключа недоступен (401), поэтому вызовы с ключом проверены только против локальной имитации API по документации APIDOCS.md.
* Цены/модели Pollinations меняются: список моделей с поддержкой edits — <https://gen.pollinations.ai/image/models>; меняйте `model` в `config/render_profiles.yaml`.
* Видео — склейка стилизованных кадров: у каждого кадра стилизуется независимо, поэтому возможно мерцание (поможет фиксированный `seed` и более «строгий» промпт).
* Файлы > 100 МБ в приватный репо не запушатся (лимит git); длинные ролики — отдельными кусками.

## 9. Длинные сцены (~3 минуты из клипов по 5 секунд)

Пакет `longscene/` + workflow `long-scene.yml` собирают сцену по сценарию: **36 кадров × 5 с = 180 с**. Оркестратор — GitHub Actions (до 6 ч), Coze остаётся тонким пультом, всё состояние лежит в `manifest.json` в приватном репозитории (можно прервать и продолжить, повторный запуск не платит за уже готовое).

### 9.1 Схема и два режима генерации

```
сценарий --LLM (coze/script_to_shots_prompt.md)--> shots.json (+ refs/*.png)  -> приватный репозиторий
plan        проверка схемы, смета (бесплатно, ключ не нужен)
keyframes   ключевые кадры (flux.2-klein-4b: референс стиля + персонажи + предыдущий кадр)  ~0.005 pollen/шт
   ⏸ ВОРОТА: пока вы не одобрили кадры (approve), платного видео не будет
clips       ai_video (wan-2.2-fast, старт/конец-кадр, 5 с) — только где нужно движение героя (~1/3 кадров)
assemble    kenburns / still — локально FFmpeg (бесплатно); жёсткие склейки (по умолчанию) или crossfade; музыка -> final/<название>.mp4
```

Состояние общее — `results/<request_id>/manifest.json` в приватном репо, поэтому режимы можно менять посреди сцены. Кто генерирует:

| Режим | Кто вызывает Pollinations | Где ключ | Что делает Actions |
|---|---|---|---|
| **actions** (по умолчанию) | GitHub Actions (`keyframes`/`clips`/`all`, `generate=true`) | секрет репо `POLLINATIONS_API_KEY` | всё: генерация, QC, склейка |
| **coze** | Coze-нода `coze/longscene_generate.py`, маленькими шагами (≈30 с) | **только в Coze** (поле `poll_key` ноды) | `plan` и `assemble` **без ключа** (`generate=false`): скачивает кадры/клипы по URL из manifest, рисует kenburns/still, склеивает |

В режиме coze Pollinations хранит результат на `media.pollinations.ai`; в manifest пишутся только URL, id задач, статусы и стоимость. Actions скачивает файлы по публичным URL (без `Authorization`), проверяет клипы (длительность, пропорции — QC) и коммитит кадры и клипы в приватный репо (URL живут ≈30 дней, поэтому копия нужна). Клип не прошёл QC — он возвращается в Coze с новым текстом запроса («variation N»), потому что одинаковый запрос вернул бы тот же кэш.

Почему так: ИИ-видео стоит денег и времени (≈0.05 pollen и минуты на клип), а наезд/отъезд/панорама по готовому кадру FFmpeg делает бесплатно. Клип с действием «привязан» к ключевым кадрам: стартовый — кадр i, конечный — кадр i+1 той же сцены (`end_frame: "next"`), поэтому склейки получаются плавными без морфинга.

### 9.2 Формат `shots.json`

Описан в докстринге `longscene/schema.py`; рабочий пример на 36 кадров: `longscene/examples/shots_example_3min.json` (12 `ai_video`, 20 `kenburns`, 4 `still`, 6 сцен, персонаж `mira`). Положите в приватный репо `scripts/<имя>/shots.json` и `scripts/<имя>/refs/*.png`. Для `wan-2.2-fast` длительность клипа фиксирована — 5 с, разрешение 480p.

### 9.3 Что нужно настроить

| Что | Где |
|---|---|
| Секрет `SCENES_REPO_TOKEN` | **всегда**: fine-grained PAT на `blender-scenes` с Contents: Read and write (workflow коммитит в приватный репо `results/<request_id>/`). `gh secret set SCENES_REPO_TOKEN --repo vadybulu-web/blender-pollinations` |
| Секрет `POLLINATIONS_API_KEY` (`sk_…`) | **только режим actions** (уже задан в репо). Режиму coze не нужен; запуск с `generate=false` ключ в шаг не передаёт. Видео-модели Pollinations — только платные (paid_only): нужен ключ с балансом pollen |
| Токены Coze | `github_token` (Actions: Read and write на `blender-pollinations`) и `scenes_token` (Contents: Read and write на `blender-scenes`); подробности и порядок — `coze/COZE_SETUP_RU.md` |
| Ключ Pollinations в Coze | поле `poll_key` ноды LS_Generate (то же значение, что константа `KEY` в Code_1) |

Токены передавайте входными параметрами Code-нод. В коде и в репозитории их нет.

### 9.4 Порядок работы

**Режим coze** (ключ только в Coze). Команды — в чат Coze, обрабатывает нода LS_Control/LS_Generate (установка — `coze/COZE_SETUP_RU.md`):

1. LLM делает `shots.json` по `coze/script_to_shots_prompt.md`; файлы и `refs/*.png` коммитятся в приватный репо.
2. `[LONGSCENE start mira-1 scripts/mira/shots.json]` — Actions `plan`: проверка и смета бесплатно, создаёт manifest.
3. `[LONGSCENE generate mira-1]` — повторять, пока в ответе «Нужен ещё вызов: ДА»: ключевые кадры по ≤3 за вызов. В конце — «ожидает одобрения».
4. `[LONGSCENE status mira-1]` — превью ключевых кадров (ссылки). Не понравились — `[LONGSCENE redo mira-1 s05,s09]` и снова `generate` (новый seed: иначе кэш вернул бы тот же кадр). Понравились — `[LONGSCENE approve mira-1]` (пишет gate=approved в manifest).
5. `[LONGSCENE generate mira-1]` — повторять: отправка ≤4 видео-задач за вызов, опрос, URL готовых клипов в manifest; `budget_cap` защищает от лишних трат.
6. `[LONGSCENE assemble mira-1]` — Actions `assemble` **без ключа**; затем `[LONGSCENE status mira-1]` — ссылка на итог в приватном репо. Упавшие клипы: `generate retry_failed=true` либо `assemble` с `allow_fallback=true`.

**Режим actions** (ключ — секрет репо): `action=start` (stage `all`: ключевые кадры и стоп у ворот) → `status` → `redo`/`approve` (stage `all` с approve: клипы и склейка) → `status`. Параметр `mode=actions` — по умолчанию.

Ручной запуск локально:

```bash
pip install -r longscene/requirements.txt
export POLLINATIONS_API_KEY=sk_...               # только в своей оболочке
python -m longscene plan --manifest work/mira/manifest.json --shots scripts/mira/shots.json   # смета, без ключа и без трат
python -m longscene keyframes --manifest work/mira/manifest.json
python -m longscene all --manifest work/mira/manifest.json --approve --max-parallel 4
```

Коды выхода CLI: 0 — готово или остановка у ворот, 2 — ошибка плана/параметров, 3 — часть кадров не удалась (`flagged`/`failed`), 4 — ключ отвергнут или бюджет исчерпан (401/402).

### 9.5 Стоимость

Оценка печатается до любых трат (`plan`). Для примера на 36 кадров (цены по умолчанию: wan-2.2-fast 0.01 pollen/с, flux.2-klein-4b 0.005/картинка; 1 pollen ≈ $1; при наличии ключа цены берутся из живого прайса):

| | pollen |
|---|---|
| ключевые кадры 36 × 0.005 | 0.180 |
| ИИ-видео 12 клипов × 5 с | 0.600 |
| **база** | **0.780** |
| с допущением повторов (клипы 25%, ключевые 30%) | ≈0.98 |
| худший случай (клипы ×3) | ≈2.03 |

Допущения о повторах — оценка, не измерение. Реальный расход смотрите в биллинге Pollinations; `cost_spent` в manifest — расчёт по тарифу.

### 9.6 Приватность и ограничения

* Репозиторий кода публичный: **логи и inputs запуска видны всем** (`request_id`, пути, `scenes_repo`). Промпты в логи не печатаются, но не кладите секреты в имена файлов/`request_id`. `upload_artifact` по умолчанию `false` — готовое видео остаётся только в приватном репо (`results/<request_id>/final/`).
* Ключевые кадры и клипы лежат на `media.pollinations.ai` (нужно для превью, референсов и передачи из Coze в Actions). Ссылки публичны по неугадываемому адресу, срок хранения ≈30 дней. Не используйте это для конфиденциальных материалов.
* Размер: клип 5 с (480p) ≈ 0.3–1 МБ; сырые ИИ-клипы коммитятся для возобновления, `norm/` — нет. Лимит файла git — 100 МБ; итоговый 3-минутный ролик ≈ 10–20 МБ.
* Лимиты: Pollinations 429/503 обрабатываются с учётом `Retry-After`; на ключ — несколько параллельных задач (`max_parallel`, по умолчанию 4).
* Не проверено на живом API (нужен ключ): реальные размер/fps/длительность выхода `wan-2.2-fast`, поведение при параллелизме 4, учёт стоимости сбойных задач, реальное время генерации. Перед большой сценой — **пилот на 3 клипа** (`--max-parallel 2`, 3 кадра `ai_video`): проверить QC, размеры и цену.

* Режим coze — дополнительно не проверено вживую: поле `result_url` в статусе задачи (в документации Pollinations оно есть; если URL окажется не публичным, нода сама скачает результат ключом и выложит на `media.pollinations.ai`), доступность `media.pollinations.ai/upload` с этим ключом, лимиты и таймаут Code-ноды Coze (скрипт рассчитан на 60 с и умеет работать без `requests`), исходящий доступ из песочницы Coze к `api.github.com` и `gen.pollinations.ai`.
* Не запускайте одновременно `generate` (Coze) и стадии Actions для одной сцены: оба пишут manifest. Запись из Coze идёт с проверкой `sha` и повтором при конфликте, но Actions коммитит файлом целиком (`concurrency` защищает только от двух запусков Actions).

### 9.7 Проверки

```bash
python -m pytest -q tests/test_longscene.py tests/test_longscene_workflow.py tests/test_longscene_control.py tests/test_longscene_generate.py tests/test_longscene_keyless.py
python tests/e2e_longscene.py     # 36 кадров, оба режима (actions и coze), шаги workflow, настоящий ffmpeg, фейковые Pollinations/GitHub, итог 180.0 с
actionlint .github/workflows/long-scene.yml
```

## AI-стадия через Modal (вместо Pollinations)

Pollinations из AI-стадии убран: модерация (fal.ai) резала сцены, баланс $0. Генерация идёт на Modal:

1. **Blender** — `blender_scripts/nyc_layout.py` строит сет (улицы NYC, забор, тоннель, банк, грузовик, Манхэттенский мост),
   ставит камеры и анимирует блокинг (собаки, прыжок через забор, взмахи ножом, стрельба, грузовик) и рендерит
   на каждый шот mist/depth-проход (ближнее = белое) + превью workbench.
2. **Modal** — `modal/wan_video.py::vace` (Wan2.1-VACE-14B + lightx2v LoRA, 8 шагов, H100, жёсткий timeout)
   превращает depth-видео Blender в фотореализм, повторяя камеру и движение; `--ref` держит одну и ту же героиню.
   Веса один раз: `modal run modal/wan_video.py::download_vace` (CPU, в Volume `wan-weights`, bf16).
3. **Звук** — MMAudio рабочей группы (`montage_gen_audio`, `gf_mmaudio.py`) по каждому клипу.
4. **FFmpeg** — склейка жёсткими склейками + звук.

Всё одной командой (каждая стадия пропускается, если её результат уже есть):

```
python -m longscene.modal_stage --shots modal/shots_blender_nyc.json --work %TEMP%\nyc_blender ^
  --blender "C:\Program Files\Blender Foundation\Blender 4.2\blender.exe" --modal D:\Tools\modal-venv\Scripts\modal.exe ^
  --ref heroine_ref.png --mmaudio-python D:\Wan2GP\venv\Scripts\python.exe ^
  --mmaudio-script D:\BionicSkills\genesis-flux\scripts\gf_mmaudio.py --out %TEMP%\nyc_run_blender.mp4
```

Стоимость: 5 шотов × 4 с (832×480, 16 fps) ≈ 45 с H100 на шот + ~30-60 с загрузка ≈ $0.3 за прогон.
Ключей в коде нет: Modal берёт токен из `~/.modal.toml`.
