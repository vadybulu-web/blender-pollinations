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
