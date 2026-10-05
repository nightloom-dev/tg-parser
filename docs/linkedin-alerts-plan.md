# План: вакансии из LinkedIn job alerts, через почту

Статус: первая фаза (шаги 1–7, 9, 10) в коде и включена по умолчанию (`MAIL_LINKEDIN=0`
выключает). Дальше — цифры replay или `/stats linkedin` (шаг 8) и решение по «Вопросу». Источник данных — 26 писем LinkedIn за
30.09–05.10.2026 (19 подборок, 7 подтверждений), снятые `mailprobe.py` вместе с телами.
Сам дамп в репозиторий не кладём: в нём имя и личный адрес владельца аккаунта, а в
ссылках токены (`midToken`, `midSig`, `savedSearchAuthToken`). Всё, что нужно для кода и
тестов, переписано ниже, без них.

## Что приходит

**Доставка.** Алерты настроены на личном аккаунте LinkedIn. Gmail этого аккаунта
автоматически пересылает их в ящик `MAIL_USER`, тот же, что читает форумы. Значит, новое
IMAP-соединение не нужно. До этой фазы все такие письма получали вердикт `foreign`, и
получают его снова при `MAIL_LINKEDIN=0`.

**Заголовки**, одинаковые у всех 26 писем:

| Заголовок | Значение | Зачем |
|---|---|---|
| `From` | `LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>` | узнать письмо |
| `X-LinkedIn-Class` | `SAVEDSEARCH` | — |
| `X-LinkedIn-Template` | `email_job_alert_digest_01` (19) / `email_job_alert_confirmation_01` (7) | вид письма |
| `Authentication-Results` (верхний, `mx.google.com`) | `dkim=pass header.i=@linkedin.com`, `arc=pass` | подлинность: 26 из 26, пересылка подпись не ломает |
| `List-Unsubscribe` | `…?savedSearchId=<id>&…` | id алерта (только у подборок) |
| `Subject` | `“<запрос>”: <компания> - <должность> posted on 10/1/26` | только первая вакансия; компанию от должности не отделить: ` - ` бывает в обоих |
| `Content-Type` | `multipart/alternative` | текстовой части хватает |

**Тело подборки** (`text/plain`; ссылки укорочены, `…` = трекинг и токены):

```
Your job alert for n8n in European Union
22 new jobs match your preferences.

Automation Engineer - Influencers
ElevenLabs
Spain
View job: https://www.linkedin.com/comm/jobs/view/4474359728/?trackingId=…&trk=eml-email_job_alert_digest_01-primary_job_list-0-jobcard_body_text_0_jobid_4474359728_ssid_<id>_fmid_…

---------------------------------------------------------


Automation Engineer (Customer Service)
Jobgether
Netherlands
This company is actively hiring
Apply with resume & profile
View job: https://www.linkedin.com/comm/jobs/view/4472881272/?trackingId=…

---------------------------------------------------------

See all jobs on LinkedIn:  https://www.linkedin.com/comm/jobs/search-results/?keywords=n8n&f_TPR=…&f_SAL=…&geoId=…
…
This email was intended for <имя> (<заголовок профиля>)
…
Unsubscribe: https://www.linkedin.com/job-alert-email-unsubscribe?savedSearchId=<id>&…
```

**Тело подтверждения** такое же, меняется только шапка: `Your job alert has been created: <запрос> in <место>.`
и `You’ll receive notifications when new jobs are posted…`. В ссылках стоит `?alertAction=markasviewed&savedSearchId=<id>&savedSearchAuthToken=…`.
В подтверждении тоже 6 настоящих вакансий, так что разбираем оба шаблона одинаково.

Правила разбора, проверенные на всех 137 блоках:

* шапка — две строки: `Your job alert for <запрос> in <место>` (подборка) или
  `Your job alert has been created: <запрос> in <место>.` (подтверждение; бывает двойной
  пробел после двоеточия) и `N new jobs match…` / `1 new job matches…` / `30+ new jobs match…`.
  Место отделяется по **последнему** ` in `: в запросе бывает `"API Integration"`;
* блок вакансии — строки до `View job: <url>`: должность, компания, локация, потом 0–2
  строки-флага из `This company is actively hiring` и `Apply with resume & profile` (других
  в выборке нет). Блоки разделены строкой из ≥ 20 `-`;
* разбор только по строкам. В должности бывают ` | `, ` - `, `/`, эмодзи и непарные кавычки
  (`🤖 Consultant "IA`), в компании — ` - ` (`Order and Chaos - Carrière`);
* `jobId` — `/comm/jobs/view/(\d+)`. Id алерта — `ssid_(\d+)` в `trk` (подборка),
  `savedSearchId=(\d+)` (подтверждение, `List-Unsubscribe`);
* с `See all jobs` начинается подвал: всё после него отрезаем. В подвале имя и заголовок профиля;
* **нет** описания, типа занятости, формата (remote/hybrid), ставки и даты публикации
  отдельной вакансии. Remote и freelance видно только там, где их вписали в должность.

## Цифры

* **В письме не больше 6 вакансий.** 19 подборок объявили 263 новых вакансии, а показали 95
  (36 %). При «30+» видно 6, остальные есть только на сайте, а сайт мы не читаем:
  правила LinkedIn запрещают, принцип тот же, что у форумов.
* У каждого алерта не больше одного письма в день. В подборках 7 алертов (n8n — US, UK, EU;
  AI automation, automation engineer, devops, Make.com OR Zapier — EU). 05.10 добавлены ещё два:
  «AI Agent…» (US) и «Integration Engineer OR "API Integration"» (EU).
* 137 блоков → 123 `jobId` → **99 разных пар (компания, должность)**. Одна роль в нескольких
  городах получает разные `jobId`: ElevenLabs «Automation Engineer - Influencers» — 6 id,
  Jobgether — 5, FullStack — 5, SoSafe — 4. Внутри одного письма такие повторы — 21 блок
  из 137. Ещё 12 `jobId` пришли в двух-трёх письмах: алерты пересекаются (n8n EU,
  AI automation EU, Make.com OR Zapier).
* **Похожи на заказ 9 из 99 ролей**, у них в должности есть freelance, contract, kontraktor
  или part-time: Data Pal (part-time, remote), Mozilla (contract), DiscoverIT Recruitment,
  ITSG Global, NTT DATA ([Staffing/Freelance]), adesso, Free-Work ×3. Семь из них из
  алерта devops, две — из automation engineer, **из трёх алертов n8n — ни одной**. Остальное — вакансии в штат.

## Что из этого следует

1. **С нынешними гейтами карточек почти не будет.** Stage 1 и stage 2 считают вакансию в
   штат «нет» всегда (`vacancy`). Кроме того, stage 2 требует `dev_evidence`, причём «не голое
   название роли», а в письме ничего, кроме названия, нет. Для «Freelance AWS Engineer» в
   цитату годится разве что «AWS». Промпты до replay не трогаем, как и для HN: сначала цифры.
2. **Настройка алертов важнее разборщика.** Широкий алерт (30+ в день) покажет 6 случайных
   вакансий. Поэтому алерты стоит пересоздать на LinkedIn с фильтрами Job type = Contract /
   Part-time / Temporary и Remote: тогда новых будет ≤ 6, и каждая хотя бы по форме контракт.
   Сейчас фильтров по типу занятости и формату (`f_JT`, `f_WT`) нет ни в одном алерте, зато во
   всех 26 письмах стоит фильтр по зарплате (`f_SAL` в ссылке «See all jobs»).
   Нужно проверить, не отрезает ли он контракты без указанной ставки. Это делается руками в
   аккаунте, код не нужен.
3. **Дедуп по роли, а не только по `jobId`.** Иначе одна роль ElevenLabs — это шесть
   прогонов stage 1 и, если повезёт, шесть карточек.

## Вопрос (после replay)

Что LinkedIn должен давать:

* **A. Карточки через пайплайн**, как форумы: «Отписал», «Блок», оценка и черновик достаются
  даром. Нужны узкие контрактные алерты (п. 2 выше) и, скорее всего, правило для объявлений
  без описания в stage 2. Правило должно включаться только для этой площадки, через `about`, и
  проверяться на `evals/hard_cases.jsonl`, чтобы не размыть гейт для остальных.
* **B. Без моделей: список «кто нанимает под n8n / automation»** раз в день или в неделю:
  компания, роль, место, ссылка. Это список компаний, которым можно предложить субподряд,
  та самая идея из README про Jobicy. Тогда в дело идут все 99 ролей, а не 9.

Первая фаза нужна для обоих вариантов. Решение — по цифрам replay из шага 8.

## Первая фаза: как легла на код

Не новый источник, а второй вид писем в `sources/mail/`: одно соединение, один курсор,
те же гарантии только-чтения, алерты и `/mail`. Подробности — в README, раздел
«LinkedIn job alerts, by mail».

1. **`sources/mail/linkedin.py`** — чистые функции, без IMAP: `is_alert`, `signed`,
   `parse(msg, text) -> (verdict, alert, jobs)`, `posts`, `role_key`.
2. **`adapter.examine()`** возвращает `(verdict, feed, posts)`; сначала LinkedIn (по `From`),
   потом форумы. При `MAIL_LINKEDIN=0` письма LinkedIn — `foreign`.
3. **Фид на алерт** `mail:li:<savedSearchId>`, таблица `mail_feeds(source, title, last_at)`.
4. **Пост на роль**, claim `mail:linkedin:<компания>|<должность>` в `mail_seen` с TTL
   (`unseen` + `claim_role`, `MAIL_LI_ROLE_TTL`, 30 дней от claim).
5. **`_handle`**: цикл по постам, claim после sink; при падении sink курсор стоит.
   Счётчики `letters`, `jobs`, `seen`, `dupes`, `rej:li_*`; строка в `mail_log` «6 из 22: …».
6. **Здоровье**: строка в `vitals()` и один алерт админам, если писем LinkedIn нет 36 часов.
7. **`scripts/mailprobe.py`**: новые заголовки, LinkedIn в `--brief` и `-o`, `--save DIR`.
8. **Replay** — ещё не сделан. Включено сразу, без него:
   `mailprobe.py 300 --brief -o li.jsonl && replay.py run li.jsonl`.
   Записать сюда, сколько ролей дошло до каждой стадии и сколько стало карточками: сначала
   на нынешних алертах, потом на контрактных.
9. **Тесты** — `test_linkedin_*` в `test_pipeline.py`, helper `li_letter()`.
10. **README** и `.env.example` (`MAIL_LINKEDIN`, `MAIL_LI_ROLE_TTL`).

### Отличия от исходного плана

* **Включено по умолчанию**, а не после replay: `MAIL_LINKEDIN=0` выключает.

* **Нет вердикта `li_no_alert`.** Письмо с вакансиями, но без id алерта, не отсеивается, а
  идёт под общим фидом `mail:li` с `WARNING` в логе: id нужен только для статистики по
  алертам, и ради статистики терять заказы не стоит.
* **Незнакомый шаблон — подсказка, а не фильтр.** `li_template` ставится, только если в
  письме нет вакансий; если тело читается как подборка, вакансии идут дальше, а шаблон
  пишется в лог.
* **`li_unsigned`** считается под `mail:li`: id алерта из неподписанного письма не берётся.
* **Тишина 36 часов** — не только строка в `/status`, но и одно сообщение админам на каждый
  перерыв. Считается от последнего *прочитанного* письма (отсеянные не в счёт) или от
  включения `MAIL_LINKEDIN`, если с тех пор писем не было.
* **Claim после очереди, а не до** — для ролей и для тем форумов: `unseen()` до sink,
  `claim_*` после. Падение между ними оставляет пост в очереди без claim, и перечитка
  находит его по claim самого sink. `release_topic` больше не нужен.
* **Блок не из трёх строк** (баннер над должностью, новый флаг, нераспознанная шапка)
  читается как есть, ключ — его `jobId`, без компании. Блок без `jobId` считается в
  `rej:li_block`, письмо — в журнал. Повтор роли пишется в журнал как `li_repeat`.

## Сознательно не делаем

* Не открываем `linkedin.com`: ни за описанием, ни за вакансиями сверх шести.
* Не храним исходные ссылки и не пишем тело письма в журнал или базу: в них токены и
  персональные данные. В журнал отсеянных писем идут тема и разобранные вакансии.
* Не делаем префильтр «только freelance/contract» в адаптере. Как и с HN, это решают модели
  и настройки алертов, а не список слов.
