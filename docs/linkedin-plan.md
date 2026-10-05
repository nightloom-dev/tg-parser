# План: вакансии из LinkedIn job alerts, через почту

Статус: план, кода нет. Источник данных — 26 писем LinkedIn за 30.09–05.10.2026 (19 подборок,
7 подтверждений), снятые `mailprobe.py` вместе с телами. Сам дамп в репозиторий не кладём:
в нём имя и личный адрес владельца аккаунта, а в ссылках токены (`midToken`, `midSig`,
`savedSearchAuthToken`). Всё, что нужно для кода и тестов, переписано ниже, без них.

Первая фаза (разбор писем → посты → пайплайн → replay) от решений ниже не зависит, и её
можно делать сразу. Что делать с результатом, решаем по цифрам replay (см. «Вопрос»).

## Что приходит

**Доставка.** Алерты настроены на личном аккаунте LinkedIn. Gmail этого аккаунта
автоматически пересылает их в ящик `MAIL_USER`, тот же, что читает форумы. Значит, новое
IMAP-соединение не нужно. Сейчас все 26 писем получают вердикт `foreign`.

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

## Первая фаза: как ложится на код

Не новый источник, а второй вид писем в `sources/mail/`: одно соединение, один курсор,
те же гарантии только-чтения, алерты и `/mail`.

1. **`sources/mail/linkedin.py`** — чистые функции, без IMAP:
   * `is_alert(msg)`: адрес из `From` (через `email.utils.parseaddr`) равен
     `jobalerts-noreply@linkedin.com`;
   * `signed(msg)`: в верхнем `Authentication-Results` от `mx.google.com` есть `dkim=pass`
     с `header.i=@linkedin.com` или `header.d=linkedin.com` (поддомены тоже годятся).
     Без этого письмо с поддельным `From` стало бы «заказом»;
   * `parse(msg) -> (verdict, alert, jobs)`: `Alert(id, query, place)`,
     `Job(job_id, title, company, location)`. Флаги-строки отбрасываем.
     Вердикты: `ok`, `li_unsigned`, `li_template` (неизвестный `X-LinkedIn-Template`, в лог
     с именем шаблона), `li_empty` (шаблон знакомый, а вакансий 0: формат поменялся,
     это `WARNING`), `li_no_alert` (не нашёлся id алерта).
2. **Диспетчер в `adapter.examine()`.** Сейчас он возвращает `(verdict, forum, post)` и
   знает только Discourse. Пусть возвращает `(verdict, feed, posts: list[Post])`, где у
   `feed` есть `.source` и `.title`. Сначала проверяется LinkedIn (по `From`, дёшево),
   потом форумы по `List-ID`. Пока `MAIL_LINKEDIN=0`, письма LinkedIn остаются `foreign`.
3. **Фид на алерт**: `mail:li:<savedSearchId>`, название `LinkedIn · <запрос> · <место>`,
   взятое из шапки письма. Так в `/stats` видно, какой алерт что-то приносит, как по сабреддитам.
   Алерты заранее неизвестны, поэтому нужна таблица `mail_feeds(source, title, last_at)` в
   `sources/mail/store.py`. Из неё берут `titles()` и `describe()`, и после рестарта тоже.
4. **Из письма — пост на роль:**
   * внутри письма одинаковые (компания, должность), после нормализации регистра и пробелов,
     склеиваются в один пост со всеми локациями;
   * claim в `mail_seen` по роли: `mail:linkedin:<компания>|<должность>`, с TTL
     (`MAIL_LI_ROLE_TTL`, 30 дней). Без TTL роль, которую компания открыла заново через
     полгода, не пройдёт никогда. Для форумов `claim_topic` не меняется, рядом появляется
     `claim_role(key, ttl)` (`INSERT … ON CONFLICT DO UPDATE … WHERE at < ?`);
   * поля `Post`:

     | Поле | Значение |
     |---|---|
     | `source` | `mail:li:<savedSearchId>` |
     | `external_id` | первый `jobId` группы |
     | `text` | должность, компания, локации — по строке; флаги и подвал не идут |
     | `url` | `https://www.linkedin.com/jobs/view/<jobId>/`, собранный из id. Исходную ссылку не храним нигде: в ней токены |
     | `author` / `author_id` | компания / `li/<компания в нижнем регистре>`: «Блок» глушит кадровые агентства |
     | `created_at` | `Date` письма; даты вакансии в письме нет |
     | `about` | «A job listing from a LinkedIn job alert for “<запрос>” in <место>: only the title, company and location; the description is on LinkedIn and is not read.» |
     | `raw` | `{"title", "job_ids", "alert"}` |
5. **`_handle` и много постов на письмо.** Цикл по постам, claim на каждый. Если sink
   падает, отпускаем claim этого поста и пробрасываем исключение: курсор остаётся за письмом,
   и при перечитке уже поставленные посты станут `dupes`. Счётчики: `letters` на фид, новый
   `jobs` (блоки в письме), `seen` (считает sink), `dupes`, а у писем без постов `rej:li_*`.
   В `mail_log` одна строка на письмо: фид, `6 из 22: <первая должность>`. В `JOURNALLED`
   добавить `li_unsigned`, `li_empty`, `li_template`: это ровно те письма, которые нужно найти глазами.
6. **Здоровье.** Алерты приходят каждый день. Если писем LinkedIn нет больше 36 часов, ломается
   пересылка в личном Gmail, а снаружи это выглядит как тишина. Нужна строка в `vitals()`;
   алерт — по желанию.
7. **`scripts/mailprobe.py`**: в `HEADERS` добавить `X-LinkedIn-Template` и
   `Authentication-Results`; `--brief` печатает фид и число вакансий; `-o` пишет все посты
   письма. Флаг `--save DIR` (сырые `.eml`, только чтение) понадобится, когда придут письма
   от новых алертов.
8. **Replay до включения.** На VPS выполнить
   `mailprobe.py 300 --brief -o li.jsonl && replay.py run li.jsonl`. Записать сюда, сколько
   ролей дошло до каждой стадии и сколько стало карточками: сначала на нынешних алертах,
   потом на контрактных.
9. **Тесты** в `test_pipeline.py`, рядом с почтовыми (helper `letter()` там же). Нужен свой
   helper `li_letter(jobs, template, signed)` по скелету выше. Случаи:
   * подборка на 4 вакансии → посты с правильными полями; в `url` и `text` нет токенов,
     имени и подвала;
   * одна роль в 4 городах → один пост с 4 локациями;
   * подтверждение разбирается, название алерта берётся из «has been created:»;
   * шапки `1 new job matches` и `30+ new jobs match`; запрос с ` in ` и кавычками;
   * должность с ` | `, ` - `, эмодзи, непарной кавычкой; строки-флаги в текст не попадают;
   * нет `dkim=pass` для linkedin.com или поддельный `From` → `li_unsigned`, ничего не в очереди;
   * неизвестный шаблон и 0 вакансий → свой вердикт и запись в журнал;
   * роль в двух алертах → во втором фиде это `dupes`; по истечении TTL роль проходит снова;
   * sink падает на середине письма → claim невставленных отпущены, курсор не сдвинут;
   * `MAIL_LINKEDIN=0` → `foreign`;
   * `titles()` знает фиды алертов после рестарта.
10. **README** (раздел рядом с «Forum job boards, by mail», строка в Layout) и
    `.env.example` (`MAIL_LINKEDIN`, `MAIL_LI_ROLE_TTL`).

## Сознательно не делаем

* Не открываем `linkedin.com`: ни за описанием, ни за вакансиями сверх шести.
* Не храним исходные ссылки и не пишем тело письма в журнал или базу: в них токены и
  персональные данные.
* Не делаем префильтр «только freelance/contract» в адаптере. Как и с HN, это решают модели
  и настройки алертов, а не список слов.
