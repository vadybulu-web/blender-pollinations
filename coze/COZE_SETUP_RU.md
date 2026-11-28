# Длинные сцены в «Рабочей группе»: как добавить две Code-ноды (пошагово)

Файл для человека, который правит workflow **rabochaya_gruppa** в Coze. Живой workflow этим файлом не меняется — все шаги вы делаете сами
(или просите Hermes/Bionic сделать по этой инструкции). **Ключ Pollinations (`sk_…`) в GitHub не уходит и в чат не пишется** — он лежит только в Coze.

## 0. Схема

```
Чат Coze  ──[LONGSCENE start …]──────────────►  LS_Control  ─► GitHub Actions: plan (без ключа)
          ──[LONGSCENE generate …] (повторять)─► LS_Generate ─► Pollinations (ключ тут) ─► manifest.json в приватном репо
          ──[LONGSCENE status|approve|redo …]──► LS_Control
          ──[LONGSCENE assemble …]─────────────► LS_Control  ─► GitHub Actions: assemble (скачивает по URL, ffmpeg, склейка; БЕЗ ключа)
```

Две новые ноды: **LS_Control** (`coze/longscene_control.py`, управление/статус/одобрение/сборка) и **LS_Generate** (`coze/longscene_generate.py`, генерация).
Команды пишутся в чат в квадратных скобках — `Start` принимает только текст, поэтому всё идёт через `USER_INPUT`.

## 1. Что нужно создать заранее (делает владелец аккаунта GitHub)

Я не могу создать токены за вас. Нужны **два fine-grained токена** (GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token).
Resource owner: `vadybulu-web`. Срок: 90 дней (запишите дату продления).

| Токен | Repository access | Permissions | Куда вставить |
|---|---|---|---|
| **GH_SCENES** (`longscene-scenes`) | Only select repositories → **только `blender-scenes`** | **Contents: Read and write** (Metadata: Read-only выставится сам) | LS_Generate `github_token`; LS_Control `scenes_token`; секрет репозитория `SCENES_REPO_TOKEN` (см. ниже) |
| **GH_ACTIONS** (`longscene-actions`) | Only select repositories → **только `blender-pollinations`** | **Actions: Read and write** (Metadata: Read-only сам) | LS_Control `github_token` |

Секрет репозитория для Actions (нужен всегда, и для режима «Coze»): `SCENES_REPO_TOKEN` = значение токена GH_SCENES.
Установить (PowerShell на ПК): `gh secret set SCENES_REPO_TOKEN --repo vadybulu-web/blender-pollinations` — команда сама попросит значение (вставьте токен; на экран он не выводится).
Сейчас в репозитории задан только `POLLINATIONS_API_KEY`; `SCENES_REPO_TOKEN` ещё нет — без него workflow остановится на проверке входов.
Секрет `POLLINATIONS_API_KEY` в репозитории уже может быть задан (режим «генерация в Actions»); для режима «Coze» он **не используется** (запуск идёт с `generate=false`, ключ в запуск не передаётся).

Секреты в Coze: значения, введённые в поля нод как литералы, видны каждому, кто может редактировать бота (так же, как константа `KEY` внутри Code_1). Токены GitHub выше ограничены одним репозиторием каждый, поэтому ущерб при утечке ограничен; вводите значения только в поля нод — не в чат и не в тексты сообщений.

Пример файла-плана и референсов в приватный репозиторий (PowerShell на ПК, `gh` уже установлен и вошёл как `vadybulu-web`):
`git clone https://github.com/vadybulu-web/blender-scenes.git D:\Projects\blender-scenes` → положите `scripts\mira\shots.json` и `scripts\mira\refs\*.png` → `git add -A; git commit -m "mira plan"; git push`
(или через сайт GitHub: репозиторий → Add file → Upload files).

## 2. Перед правкой Coze

1. Откройте бота «Рабочая группа» → workflow `rabochaya_gruppa`. Работайте в **черновике**; публикуйте только после теста (§5).
2. Сохраните бэкап канваса тем же способом, что и раньше (в `D:\AI\coze-inventory\veo_work\` лежат скрипты `apply_media*.mjs` и бэкапы `canvas.bak-*.json`).
3. Узлы 810001 «Файлы?», Code_1 и остальные **не трогаем**.

## 3. Добавить ветку и две ноды

### 3.1 Условие «Длинная сцена?» сразу после Start
1. Добавьте узел **Condition** `LS_Route`. Разрежьте ребро Start → «Файлы? 810001» и вставьте его между ними (как это делали для 810001).
2. Условие ветки `true`: `USER_INPUT` **содержит** `[LONGSCENE` (оператор «содержит»).
3. Ветка `false` (иначе) → в «Файлы? 810001», как было.

### 3.2 Второе условие «generate?»
1. Ветка `true` из `LS_Route` → новый **Condition** `LS_IsGenerate`: `USER_INPUT` **содержит** `[LONGSCENE generate`.
2. `true` → нода **LS_Generate**; `false` → нода **LS_Control**.

### 3.3 Нода LS_Control (Code, Python)
1. Добавьте **Code** → язык Python → название `LS_Control`.
2. Код: целиком содержимое файла `coze/longscene_control.py`. Где взять: на ПК `D:\Projects\blender-pollinations\coze\longscene_control.py` (открыть в блокноте → Ctrl+A → Ctrl+C) или на GitHub: `vadybulu-web/blender-pollinations` → файл → кнопка **Raw** → Ctrl+A → Ctrl+C. Вставьте вместо шаблонного кода ноды. Точка входа `async def main(args)` уже внутри.
3. **Входные параметры** (Input), все типа String:

| Имя | Значение |
|---|---|
| `q` | **ссылка** (Reference) → Start.`USER_INPUT` |
| `github_token` | **литерал**: токен GH_ACTIONS |
| `scenes_token` | **литерал**: токен GH_SCENES |
| `repo` | `vadybulu-web/blender-pollinations` |
| `scenes_repo` | `vadybulu-web/blender-scenes` |
| `mode` | `coze` |

4. **Выходные параметры** (Output): `answer` (String), `state` (String), `result_json` (String). Имена должны совпадать с ключами, которые возвращает скрипт, буква в букву — иначе Coze выдаст пустое значение или ошибку.
5. Таймаут ноды: оставьте 60 с (скрипт делает 2–4 запроса по 12 с максимум).

### 3.4 Нода LS_Generate (Code, Python)
1. **Code** → Python → `LS_Generate`, код — содержимое `coze/longscene_generate.py` (откуда брать — как в п. 3.3).
2. **Входные параметры:**

| Имя | Значение |
|---|---|
| `q` | **ссылка** → Start.`USER_INPUT` |
| `github_token` | **литерал**: токен GH_SCENES (Contents: Read and write) |
| `poll_key` | **литерал**: ключ Pollinations — **то же значение, что константа `KEY` в Code_1**: откройте Code_1, скопируйте значение из кода и вставьте в это поле (в чат и в файлы не копируйте) |
| `scenes_repo` | `vadybulu-web/blender-scenes` |
| `budget_cap` | `2.5` (лимит трат по manifest в pollen; для пилота ставьте `0.3`) |
| `time_budget_s` | `30` |

3. **Выходные параметры:** `answer` (String), `cont` (Boolean), `state` (String), `result_json` (String) — имена точно такие (скрипт возвращает именно эти ключи).
4. Таймаут ноды: если интерфейс позволяет, поставьте 120 с и **заведите в таблице Input** ещё один параметр `hard_limit_s` (String) = `110` (скрипт читает только параметры, объявленные во входах ноды); иначе оставьте 60 с — по умолчанию скрипт сам укладывается в 55 с.

### 3.5 Подключить результат к ответу
`End 900001` берёт `output1` из **Variable Merge_1.Group1** (первое непустое значение). Откройте узел Variable Merge_1 → группа Group1 → добавьте две переменные
`LS_Control.answer` и `LS_Generate.answer` и поставьте их **выше** остальных (первыми); затем проведите рёбра `LS_Control → Variable Merge_1` и `LS_Generate → Variable Merge_1`.

## 4. Команды (писать в чат)

| Что сделать | Команда |
|---|---|
| Проверить план и смету, создать manifest (бесплатно) | `[LONGSCENE start mira-1 scripts/mira/shots.json]` |
| Сделать ключевые кадры (повторять, пока в ответе «Нужен ещё вызов: ДА») | `[LONGSCENE generate mira-1]` |
| Показать статус, превью кадров, ссылки | `[LONGSCENE status mira-1]` |
| Одобрить кадры | `[LONGSCENE approve mira-1]` |
| Отклонить кадры и переделать | `[LONGSCENE redo mira-1 s05,s09]`, затем `generate` |
| Сгенерировать видео-клипы (повторять) | `[LONGSCENE generate mira-1]` (после approve сама перейдёт к клипам) |
| Показать, что будет сделано, без запросов и трат | `[LONGSCENE generate mira-1 dry_run=true]` |
| Повторить упавшие | `[LONGSCENE generate mira-1 retry_failed=true]` |
| Собрать итоговое видео (Actions, без ключа) | `[LONGSCENE assemble mira-1]`, затем `[LONGSCENE status mira-1]` |

Скобки и слово `LONGSCENE` обязательны. Параметры вида `key=value` допустимы только из белого списка (`phase`, `max_units`, `max_submit`, `budget_cap`, `time_budget_s`,
`retry_failed`, `dry_run`, `allow_fallback`, `audio_path` …). Токены, ключ и репозитории из текста **игнорируются** — они берутся только из полей ноды.

Каждый вызов `generate` — один небольшой шаг (≈30 с): до 3 ключевых кадров или до 4 новых видео-задач + опрос уже отправленных.
Весь цикл 36 кадров — десятки вызовов; пишите «продолжай»/повторяйте команду (или настройте цикл, §6).

## 5. Тест после добавления (в порядке возрастания риска)

1. «Тестовый запуск» ноды LS_Generate с `q` = `[LONGSCENE generate нет-такого dry_run=true]` → в `answer` «manifest не найден…»: доказывает, что токен GitHub и маршрутизация работают, а в Pollinations запросов не было.
2. Положите в приватный репозиторий пример: `scripts/mira/shots.json` и `scripts/mira/refs/{mira,style}.png` (пример плана — `longscene/examples/shots_example_3min.json`; картинки-референсы подготовьте сами).
3. `[LONGSCENE start mira-1 scripts/mira/shots.json]` → через 1–2 минуты `[LONGSCENE status mira-1]`: manifest создан, кадров 36, смета видна в логе запуска Actions (вкладка Actions → «Long Scene», шаг Run stage).
4. `[LONGSCENE generate mira-1 dry_run=true]` → «would_generate: s01», ничего не потрачено.
5. **Пилот** — копия плана на 3 кадра (1 `ai_video`, 2 `kenburns`), `budget_cap=0.3`: `generate` до «ожидает одобрения» → `status` (смотрим превью) → `approve` → `generate` до «Все ИИ-клипы сгенерированы» → `assemble` → `status` (ссылка на итог в приватном репо). Проверьте: размер/длительность клипа (QC), время генерации, реальную стоимость в биллинге Pollinations (скрипт считает по тарифу).
6. Только после этого — полный план на 36 кадров.

## 6. Цикл вместо ручных «продолжай» (необязательно, не проверялось в интерфейсе)

Узел **Loop** (по счётчику, максимум 30) с LS_Generate внутри и условием выхода по `cont == false`. Я не могу проверить, как ваша версия редактора Coze обрабатывает Loop и накопление `answer`;
начните с ручных повторов, а цикл добавьте, когда убедитесь, что одиночные вызовы работают. Лимит шлюза 170 с относится ко всему запросу чата, поэтому внутри одного запроса
безопасно 2–3 прохода по ≈30 с; длиннее — разбивайте на несколько сообщений.

## 7. Безопасность

* Ключ Pollinations хранится только в поле `poll_key` ноды LS_Generate (как и константа `KEY` в Code_1 — видим тем, кто редактирует бота). Скрипт отправляет его только в заголовок `Authorization`, не пишет ни в URL, ни в manifest, ни в ответ; в сообщениях об ошибках он вырезается.
* Манифест, кадры и клипы лежат в **приватном** `blender-scenes`. Ключевые кадры и клипы дополнительно лежат на `media.pollinations.ai` под неугадываемыми публичными URL ≈30 дней — не используйте для конфиденциальных материалов. Actions скачивает их и коммитит в приватный репо (там они остаются).
* `budget_cap` — защита от случайных трат: новые платные запросы не уходят, если потрачено + в полёте + цена > лимита. Видео не отправляется, пока ворота не одобрены (`approve`).
* Токены GitHub ограничены каждый одним репозиторием. Срок действия 90 дней — продлевайте.

## 8. Если что-то не так

| Симптом | Причина / что делать |
|---|---|
| `manifest не найден` | не сделан `start` (plan) или запуск Actions ещё идёт/упал: Actions → Long Scene |
| `GitHub HTTP 403/404` | токен без Contents: Read and write на `blender-scenes` или не тот репозиторий |
| `dispatch: HTTP 403/404` | у GH_ACTIONS нет Actions: Read and write или в workflow нет файла `long-scene.yml` на ветке `main` |
| `ключ отвергнут` | неверный `poll_key` (401) |
| `бюджет/баланс исчерпан` | 402: пополнить Pollinations или ключ с лимитом |
| `лимит запросов Pollinations` | 429/503: повторите через минуту (попытка не списывается) |
| `не все клипы готовы` при assemble | не все клипы сгенерированы: `generate`, либо `assemble` с `allow_fallback=true` (Ken Burns вместо упавших) |
| В Code-ноде `import`-ошибка `requests` | не страшно: скрипты сами переключаются на `urllib` |
| Нет ответа при долгом вызове | уменьшите `max_units`/`max_submit`, `time_budget_s=20` |

## 9. Откат
Отключите условие `LS_Route` (или удалите три новые ноды) — workflow вернётся к v0.0.35. Данные сцен (manifest) в приватном репозитории не затрагиваются.
