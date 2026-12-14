# AI Agent Terminal

**Локальный ИИ-агент с 24 готовыми инструментами. Свой ключ, свои данные.**

Локальная альтернатива облачным чатам: один Python-процесс, терминальный веб-интерфейс и уже
настроенный набор инструментов — веб-поиск, крипто-аналитика, SEO-исследование, SVG и картинки,
память. Без аккаунтов и телеметрии: работает с любым OpenAI-совместимым провайдером, включая
локальные модели через Ollama, LM Studio или vLLM.

![AI Agent Terminal](assets/ai-agent-16x9.png)

## Зачем

Обычно «ИИ-агент» — это пустой чат и головоломка из конфигов: MCP-серверы, схемы инструментов,
ключи, env-файлы. Здесь инструменты **уже подключены** и работают, а спросить нужно одну вещь —
ключ провайдера.

- **24 инструмента из коробки** — у каждого описание, которое модель понимает сразу
- **Любой провайдер** — ASI1, OpenAI, OpenRouter, Groq, DeepSeek, Ollama, LM Studio, vLLM, свои шлюзы
- **Данные локально** — чаты, память, ключи и сгенерированные файлы остаются на машине
- **Терминальный интерфейс** — тёмный, удобный с клавиатуры и с телефона (PWA)
- **Реальные артефакты** — код, SVG-файлы, картинки, отчёты, а не только сообщения

## Инструменты

| Категория | Инструменты |
| --- | --- |
| Веб | `web_fetch`, `http_get`, `news_search`, `crypto_news`, `exa_search` |
| Крипта | `btc_price`, `btc_report`, `btc_klines`, `btc_etf`, `btc_forecast` |
| SEO | `semantic_core` (подсказки Google/Яндекс), `exa_search` |
| Медиа | `generate_image` (SVG пишется кодом в чате и сохраняется автоматически) |
| Файлы | `read_file`, `write_file`, `list_dir`, `search_text`, `shell` |
| Состояние | `remember`, `recall`, `forget`, `chat_history` |
| Прочее | `datetime`, `calculate` |

Инструменты, которым нужны ключи, говорят об этом честно: `exa_search` требует `EXA_API_KEY`,
генерация картинок идёт через твоего провайдера, BTC-инструменты обращаются к публичному воркеру.

## Быстрый старт (Docker)

Самый простой путь — одна команда, всё внутри (Python, SVG-рендерер, ImageMagick):

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
cp .env.example .env          # вписать ключ провайдера в LLM_API_KEY
docker compose up -d --build  # http://localhost:8020
```

Или установщиком:

```bash
curl -fsSL https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.sh | bash
```

Windows (PowerShell, нужен Docker Desktop):

```powershell
irm https://raw.githubusercontent.com/Matros777/ai-agent-terminal/main/install.ps1 | iex
```

После запуска открой интерфейс, нажми **⚙** в шапке и добавь любого OpenAI-совместимого
провайдера: пресет (ASI1, OpenRouter, Ollama, LM Studio, Groq, DeepSeek) или свой base URL с ключом.
Затем загрузи список моделей, добавь нужные и нажми «Использовать».

## Быстрый старт (из исходников)

Требуется: Python 3.10+, `librsvg2-bin` (для SVG → PNG), опционально ImageMagick.

```bash
git clone https://github.com/Matros777/ai-agent-terminal.git
cd ai-agent-terminal
cp .env.example .env          # вписать ключ провайдера в LLM_API_KEY
python3 server.py             # http://localhost:8020
```

Опционально: `AUTH_EMAIL` + `RESEND_API_KEY` включают вход по коду на почту и PIN. Без них
приложение открыто на локальной машине — это нормально для настольной установки и плохо для
публичного интернета.

## Провайдеры

Подходит любой OpenAI-совместимый эндпоинт:

```bash
LLM_API_KEY=...
LLM_BASE_URL=https://api.asi1.ai/v1
LLM_MODEL=asi1
```

Локальные модели (без облака и оплаты):

```bash
LLM_API_KEY=ollama
LLM_BASE_URL=http://127.0.0.1:11434/v1
LLM_MODEL=qwen2.5:7b
```

Модели без нативного вызова инструментов тоже работают — агент переходит на вызовы через промпт.

## Конфигурация

Полный список — в [`.env.example`](.env.example). Обязателен только ключ провайдера.

## Безопасность

- `shell`, `read_file`, `write_file` работают **в песочнице процесса** (рекомендуется контейнер).
  Не выставляй инстанс с этими инструментами недоверенным пользователям.
- Веб-интерфейс умеет вход по коду на почту + PIN, с лимитами, блокировкой IP и HttpOnly-cookie —
  рассчитан на инстанс одного владельца.
- Никакой телеметрии. Наружу уходят только запросы к провайдеру и включённым инструментам.

## Лицензия

GNU AGPL-3.0 — см. [LICENSE](LICENSE).

## Статус

Проект в активной разработке: интерфейс и инструменты готовы, упаковка в Docker и установщики —
следующий шаг. Смотри [README.md](README.md) на английском как основной источник.
