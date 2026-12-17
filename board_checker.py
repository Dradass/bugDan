"""Проверки бага при переносе его карточки по столбцам доски (endpoint /check-work-item сервера).
Срабатывают только для карточек с тегом AICheck (если задан CHECK_TAG); какие проверки выполняются в каком столбце,
задается в секции "columns" config.json (имена проверок - ключи CHECKS)."""
import html
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

import requests

import bug_fixer
from bug_fixer import ask_claude, usage_summary
from product_help import Fragment, find_help
from tfs import (COMMENT_PREFIX, History, PullRequest, WorkItem, add_workitem_comment, create_workitem_comment,
                 find_workitem_comment, get_pull_request, html_to_text, linked_commits, linked_pull_requests,
                 load_history, load_workitem, mention_html, move_to_board_column, set_workitem_tag,
                 update_workitem_comment)

# Тег карточки, при котором выполняются проверки ("AICheck"); пустой, None или не задан - проверяются все баги
CHECK_TAG = None
# Тег карточки, в которой нет информации о решении бага; по нему правило стиля доски красит карточку в коралловый
WARNING_TAG = "AIWarning"
# Куда проверка закрытия (check_closing) возвращает карточку, если закрыть ее нельзя
FINALIZING_COLUMN = "Finalizing"
# Теги бэкпорта (backport.py): бэкпорт запускается при переносе в столбец с действием backport, а карточку с ними
# нельзя закрыть.
# Первый - основной, он указывается в комментариях.
BACKPORT_TAG = "AIBackport"
BACKPORT_TAGS = (BACKPORT_TAG, "Backport")
NEEDS_BACKPORT_STATUS = "нужен бэкпорт"
# Начало комментария карточки, в котором собраны итоги проверок: по строке "<столбец>: <итог>" на каждый столбец,
# в котором карточка проверялась
STATUS_HEADER = "[bugDan] результаты проверок:"
# Итог пройденной проверки; при следующих переносах в этот столбец карточка не проверяется
STATUS_PASSED = "ОК"
NO_DECISION_STATUS = "нет информации о решении бага"
# Модель, которая оценивает объяснение в карточке, почему баг не будет исправлен; None - bug_fixer.SLUG_MODEL
DECISION_MODEL: str | None = None
MAX_NOTES = 20000  # Сколько последних символов комментариев и дополнений текста бага передается Claude
DESCRIPTION_MODEL: str | None = None  # Модель, которая оценивает, можно ли воспроизвести баг по описанию; None - bug_fixer.MODEL
MAX_DESCRIPTION = 20000  # Сколько первых символов описания бага передается Claude
MAX_REFERENCES = 3  # Сколько карточек, на которые ссылается описание бага, передается Claude
MAX_REFERENCE = 10000  # Сколько первых символов описания каждой из них передается Claude

# Ссылка на pull request: https://<сервер>/<коллекция>/<проект>/_git/<репозиторий>/pullrequest/<номер>
PR_LINK_RE = re.compile(r"https?://[^\s\"'<>]+/_git/[^/\s\"'<>]+/pullrequest/\d+", re.IGNORECASE)
# Ссылка на коммит: https://<сервер>/<коллекция>/<проект>/_git/<репозиторий или его id>/commit/<sha>
COMMIT_LINK_RE = re.compile(r"https?://[^\s\"'<>]+/_git/[^/\s\"'<>]+/commit/[0-9a-f]{7,40}", re.IGNORECASE)
# Комментарии бота, которые только повторяют уже найденные ссылки на pull request и коммиты: итоги проверок
# (UNCLEAR_DESCRIPTION_COMMENT, MISSING_DECISION_COMMENT, UNFINISHED_PR_COMMENT, BACKPORT_REQUIRED_COMMENT)
# и ошибки бэкпорта (*_COMMENT в backport.py). Ссылки из них не учитываются: иначе pull request, который отвязали
# от карточки, снова находился бы в комментарии бота о нем, и карточку нельзя было бы закрыть.
# При правке начала этих шаблонов нужно поправить и выражение.
BOT_ECHO_RE = re.compile(r"^\[Bugdan\]:[^,]*,\s*(?:карточка перенесена в столбец|баг пока нельзя закрыть"
                         r"|бэкпорт не выполнен)", re.IGNORECASE)
# Комментарий бота с итогом бэкпорта (RESULT_COMMENT в backport.py): в первой строке - ссылка на исходный
# pull request или коммит (повтор, не учитывается), дальше - созданные pull request бэкпорта
BOT_BACKPORT_RESULT_RE = re.compile(r"^\[Bugdan\]:[^,]*,[^\n]*для бэкпорта изменений из", re.IGNORECASE)

DECISION_PROMPT = """Баг перенесен в столбец "{column}", но с ним не связаны pull request или коммит с исправлением.
Ниже - комментарии к багу и текст, который дописали в описание бага, с указанием авторов.
Определи, объяснил ли кто-либо из них одну из двух вещей:
1) почему баг не будет исправлен (например: не воспроизводится, дубликат, поведение соответствует замыслу,
   проблема в данных или настройках);
2) где баг уже исправлен - например, словесное объяснение, в какой задаче/релизе/компоненте это сделано,
   или ссылка на исправление (на задачу, коммит, pull request, изменения в коде или конфигурации).
Первой строкой ответь только "ДА" или "НЕТ", второй строкой - обоснование одним предложением
(с указанием, к какому из двух случаев относится объяснение).

Баг #{id}: {title}
---
{notes}
---"""

DESCRIPTION_PROMPT = """Ниже - описание бага. Оцени, сможет ли разработчик однозначно воспроизвести баг по этому описанию.
Проверь:
- шаги воспроизведения понятны, последовательны и достаточны;
- понятно, какой результат наблюдается и какой ожидается: оба описаны конкретно и не противоречат друг другу
  и шагам (например, ожидаемый результат не совпадает с наблюдаемым и не пуст).
  Особых разделов или заголовков в описании не требуется - важно, чтобы эти сведения были понятны из текста;
- понятно окружение: к какому продукту относится баг (продукт может быть указан тегами карточки), а также ОС,
  версия, браузер, настройки или данные - только если без них баг действительно не воспроизвести.
  Версия, в которой найден баг, может быть указана в поле карточки Found In Version (приведено ниже) -
  тогда в описании ее можно не повторять.
Раздел "Пояснение" необязателен: если он пустой, это не проблема.
Не придирайся к стилю и к мелочам, которые разработчик легко восполнит сам. Содержимое изображений
([изображение: ...]) тебе недоступно - не считай проблемой то, что могло быть показано на них.
{references_rule}
Первой строкой ответь только "ДА" (баг можно воспроизвести) или "НЕТ". Если "НЕТ" - в следующих строках перечисли,
что непонятно или чего не хватает, каждую проблему одной строкой, начинающейся с "- ".

Теги карточки: {tags}
Область (Area): {area}
Найдено в версии (Found In Version): {version}
---
{description}
---{references}{help}"""

# Дописывается к DESCRIPTION_PROMPT, если описание бага ссылается на другие карточки
REFERENCES_RULE = """Описание бага ссылается на другие карточки, их описания приведены ниже. Если в описании бага сказано,
что он аналогичен другой карточке (те же шаги или требования, но, например, для другого продукта или компонента),
шаги и результаты в нем можно не повторять: тогда оцени, понятно ли расписано в той карточке, что происходит
и что ожидается, и ясно ли из описания бага, чем он от нее отличается."""

# Описание связанной карточки в DESCRIPTION_PROMPT
REFERENCE_BLOCK = """

Связанная карточка {url}:
---
{text}
---"""

# Дописывается к DESCRIPTION_PROMPT, если для столбца включена справка (use_help) и в ней нашлись похожие фрагменты
HELP_RULE = """

Ниже - выдержки из справки по продукту, подобранные автоматически по тексту бага. Они могут быть неполными
или не относиться к багу. Используй их только чтобы понять упомянутые в описании экраны, настройки и термины:
если по справке ясно, где и как выполнить шаг, не считай этот шаг непонятным. Не требуй от автора бага
пересказывать справку и не оценивай саму справку."""

# Фрагмент справки в HELP_RULE
HELP_FRAGMENT = """

Справка, страница "{title}"{heading} (раздел справки: {section}):
---
{text}
---"""

UNCLEAR_DESCRIPTION_COMMENT = """{person}, карточка перенесена в столбец {column}, но по описанию бага его не получится \
однозначно воспроизвести:<br>
{problems}<br>
Уточните описание бага."""

MISSING_DECISION_COMMENT = """{person}, карточка перенесена в столбец {column}, но в ней нет информации о решении бага.<br>
{abandoned}Нужно одно из:<br>
1. Связанный pull request (не отмененный) или коммит с исправлением в разделе Development - их нет.<br>
2. Ссылка на pull request (не отмененный) или коммит в комментариях - ее нет.<br>
3. Объяснение в комментарии или в тексте бага, почему баг не будет исправлен - {explanation}.<br>
Добавьте недостающую информацию.{moved}{override}"""

# Дописывается к MISSING_DECISION_COMMENT при переносе в Closed: карточка возвращается в Finalizing,
# проверку можно отключить
CLOSED_OVERRIDE_HINT = """<br>Если вы уверены, что баг закрыт правильно, снимите с карточки теги {tag} и {warning} \
и снова перенесите ее в столбец {column} - тогда при переносе по доске она больше не будет проверяться."""

UNFINISHED_PR_COMMENT = """{person}, карточка перенесена в столбец {column}, но связанные pull request не завершены:<br>
{prs}<br>
{moved}"""

BACKPORT_REQUIRED_COMMENT = """{person}, баг пока нельзя закрыть: на карточке {tags}, значит, исправление \
нужно перенести в ветки версий (бэкпорт). Бэкпорт запускается, когда карточку переносят в столбец {column}.<br>
{moved}"""

ABANDONED_PR_BLOCK = """Все связанные pull request отменены и не считаются исправлением:<br>
{prs}<br>"""

PR_STATUSES = {"active": "в работе", "abandoned": "отменен", "completed": "завершен"}

log = logging.getLogger("bugdan")

# Проверки обращаются к TFS и Claude, поэтому идут в фоне по одной, а сервер сразу отвечает TFS.
_checks = ThreadPoolExecutor(max_workers=1, thread_name_prefix="board-check")
# Проверка карточки: check(item, url, history, column, use_help) возвращает итог для комментария STATUS_HEADER;
# column - столбец, в который перенесли карточку, use_help - использовать ли справку по продукту (настройка "use_help"
# столбца в config.json; справку использует check_bug_description, остальные проверки флаг пока не используют)
Check = Callable[[WorkItem, str, History, str, bool], str]
# Проверки, которые ждут запуска: номер карточки -> (имена проверок из CHECKS, ссылка, столбец, use_help).
# У карточки ждут проверки только одного переноса: если карточку быстро двигают по доске, ждущие проверки
# заменяются проверками для последнего переноса.
_pending: dict[int, tuple[tuple[str, ...], str, str, bool]] = {}
_pending_lock = threading.Lock()


def submit_checks(bug_id: int, url: str, column: str, names: Sequence[str], use_help: bool = False) -> None:
    """Ставит в очередь проверки names (ключи CHECKS) карточки, перенесенной в столбец column; они выполнятся
    по порядку. use_help - использовать ли в них справку по продукту. Если проверки этой карточки уже ждут запуска,
    они заменяются новыми."""
    with _pending_lock:
        replaced = bug_id in _pending
        _pending[bug_id] = (tuple(names), url, column, use_help)
    what = ", ".join(names) + (" со справкой" if use_help else "")
    if replaced:
        log.info("Карточка %s: проверки %s (столбец %s) заменили ждущие в очереди проверки этой карточки",
                 bug_id, what, column)
        return
    log.info("Карточка %s: проверки %s (столбец %s) поставлены в очередь", bug_id, what, column)
    _checks.submit(_run_pending, bug_id)


def _run_pending(bug_id: int) -> None:
    """Выполняет последние поставленные в очередь проверки карточки."""
    with _pending_lock:
        names, url, column, use_help = _pending.pop(bug_id)
    _run_check(names, bug_id, url, column, use_help)


def parse_statuses(comment_html: str) -> dict[str, str]:
    """Итоги проверок из HTML комментария STATUS_HEADER: столбец -> итог, в порядке строк."""
    statuses = {}
    for line in html_to_text(comment_html).removeprefix(STATUS_HEADER).splitlines():
        column, sep, result = line.partition(":")
        if sep and column.strip():
            statuses[column.strip()] = result.strip()
    return statuses


def column_status(statuses: dict[str, str], column: str) -> str | None:
    """Итог проверки в столбце column (без учета регистра); None, если в нем карточка не проверялась."""
    return next((result for name, result in statuses.items() if name.lower() == column.lower()), None)


def is_passed(result: str | None) -> bool:
    # "ОК" может быть набран и латиницей
    return (result or "").upper() in (STATUS_PASSED.upper(), "OK")


def record_status(item: WorkItem, url: str, column: str, result: str) -> None:
    """Записывает итог проверки в столбце column в комментарий STATUS_HEADER: меняет строку этого столбца
    или дописывает ее, а если комментария нет - создает его. Ошибка пишется в лог и проверку не прерывает."""
    try:
        comment = find_workitem_comment(url, STATUS_HEADER)
        # Строка столбца остается на своем месте, а новый столбец дописывается в конец
        statuses = {(column if name.lower() == column.lower() else name): r
                    for name, r in (parse_statuses(comment[1]) if comment else {}).items()}
        statuses[column] = result
        text = "<br>".join([html.escape(STATUS_HEADER)] +
                           [f"{html.escape(name)}: {html.escape(r)}" for name, r in statuses.items()])
        if comment:
            update_workitem_comment(url, comment[0], text, prefix="")
        else:
            create_workitem_comment(url, text, prefix="")
        log.info("Карточка %s: итог проверки в столбце %s записан в комментарий: %s", item.id, column, result)
    except (RuntimeError, ValueError, requests.RequestException) as e:
        log.error("Карточка %s: не удалось записать итог проверки в комментарий: %s", item.id, e)


def _run_check(names: Sequence[str], bug_id: int, url: str, column: str, use_help: bool = False) -> None:
    """Загружает карточку и ее историю и выполняет для них по порядку проверки names (ключи CHECKS). Их общий итог
    записывается в комментарий STATUS_HEADER: ОК, если пройдены все, иначе итоги непройденных через "; ".
    Проверки пропускаются, если карточку уже унесли из столбца column, в который ее перенесли, или если проверка
    в этом столбце уже пройдена (по комментарию STATUS_HEADER)."""
    try:
        item = load_workitem(url, with_comments=False)
        if item.board_column.strip().lower() != column.strip().lower():
            log.info("Карточка %s: проверки для столбца %s пропущены, карточка уже в столбце %s", bug_id, column,
                     item.board_column or "-")
            return
        comment = find_workitem_comment(url, STATUS_HEADER)
        # Тег бэкпорта могли поставить после успешной проверки закрытия: тогда карточку проверяем снова
        recheck = "check_closing" in names and backport_tags(item.tags)
        if comment and is_passed(column_status(parse_statuses(comment[1]), column)) and not recheck:
            log.info("Карточка %s: проверки для столбца %s пропущены, они уже пройдены", bug_id, column)
            return
        history = load_history(item)
        # Комментарий с итогами не должен попадать в оценку Claude и в поиск ссылок
        history.comments = [(author, text) for author, text in history.comments
                            if not html_to_text(text).startswith(STATUS_HEADER)]
        results = [CHECKS[name](item, url, history, column, use_help) for name in names]
        record_status(item, url, column, "; ".join(r for r in results if not is_passed(r)) or STATUS_PASSED)
    except SystemExit as e:  # ask_claude сообщает об ошибке через sys.exit("текст")
        log.error("Карточка %s: ошибка проверки: %s", bug_id, e.code)
    except Exception:
        log.exception("Карточка %s: ошибка проверки", bug_id)


def referenced_items(item: WorkItem) -> list[tuple[str, WorkItem]]:
    """(ссылка, карточка) для первых MAX_REFERENCES карточек, на которые ссылается описание бага.
    Карточка, которую не удалось загрузить, пропускается с предупреждением в логе."""
    found = []
    for link in item.referenced[:MAX_REFERENCES]:
        try:
            found.append((link, load_workitem(link, with_comments=False)))
        except (RuntimeError, ValueError, requests.RequestException) as e:
            log.warning("Карточка %s: связанная карточка %s пропущена: %s", item.id, link, e)
    return found


def help_text(fragments: list[Fragment]) -> str:
    """Блок фрагментов справки для промпта (HELP_RULE); пусто, если фрагментов нет."""
    if not fragments:
        return ""
    return HELP_RULE + "".join(HELP_FRAGMENT.format(
        title=f.title, heading=f', раздел "{f.heading}"' if f.heading else "", section=f.section or "-", text=f.text)
        for f in fragments)


def description_problems(item: WorkItem, references: list[tuple[str, WorkItem]],
                         help_fragments: list[Fragment] = ()) -> list[str]:
    """Что мешает воспроизвести баг по описанию (с учетом карточек references, на которые оно ссылается,
    и фрагментов справки help_fragments), по оценке Claude; пустой список - баг можно воспроизвести."""
    prompt = DESCRIPTION_PROMPT.format(
        tags=", ".join(item.tags) or "нет", area=item.area or "-", version=item.found_in_version or "не указана",
        description=item.text[:MAX_DESCRIPTION],
        references_rule=REFERENCES_RULE if references else "",
        references="".join(REFERENCE_BLOCK.format(url=link, text=ref.text[:MAX_REFERENCE]) for link, ref in references),
        help=help_text(list(help_fragments)))
    res = ask_claude(Path(__file__).resolve().parent, prompt, DESCRIPTION_MODEL or bug_fixer.MODEL, tools="",
                     max_turns=1)
    log.info("Карточка %s: оценка описания бага: %s", item.id, usage_summary(res))
    verdict, _, details = res["result"].strip().partition("\n")
    if re.sub(r"\W", "", verdict).upper() == "ДА":
        return []
    problems = [line.strip().lstrip("-*• ").strip() for line in details.splitlines() if line.strip()]
    return problems or [verdict.strip() or "описание бага непонятно"]


def check_bug_description(item: WorkItem, url: str, history: History, column: str, use_help: bool) -> str:
    """Проверяет, что баг можно воспроизвести по описанию (с учетом карточек, на которые оно ссылается, а если
    use_help - и похожих фрагментов справки по продукту; оценивает Claude). Если нет - добавляет в карточку
    комментарий с упоминанием последнего, кто правил описание бага, и тег WARNING_TAG, если да - снимает этот тег.
    Возвращает итог для комментария STATUS_HEADER."""
    fragments = find_help(item.id, item.title, item.text) if use_help else []
    if problems := description_problems(item, referenced_items(item), fragments):
        person = history.description_editor or history.last_assigned_to
        add_workitem_comment(url, UNCLEAR_DESCRIPTION_COMMENT.format(
            person=mention(url, person), column=html.escape(column),
            problems="<br>".join(f"- {html.escape(p)}" for p in problems)))
        log.warning("Карточка %s: баг не воспроизвести по описанию (%s), в карточку добавлен комментарий", item.id,
                    "; ".join(problems))
        mark_warning(item, url, True)
        return "баг не воспроизвести по описанию: " + "; ".join(problems)
    log.info("Карточка %s: описание бага в порядке", item.id)
    mark_warning(item, url, False)
    return STATUS_PASSED


def link_source(comment_html: str) -> str:
    """Часть HTML комментария, в которой ищутся ссылки на pull request и коммиты: без повторов ссылок
    в комментариях бота (BOT_ECHO_RE, BOT_BACKPORT_RESULT_RE). Ссылки на pull request, которые бот создал
    сам (исправление, бэкпорт), учитываются: к карточке они не привязываются."""
    text = html_to_text(comment_html)
    if BOT_ECHO_RE.match(text):
        return ""
    if BOT_BACKPORT_RESULT_RE.match(text):
        parts = re.split(r"<br\s*/?>", comment_html, maxsplit=1, flags=re.IGNORECASE)
        return parts[1] if len(parts) > 1 else ""
    return comment_html


def links_in_comments(comments: list[tuple[dict, str]], pattern: re.Pattern) -> list[str]:
    """Ссылки по шаблону pattern в комментариях карточки, новые первыми, без повторов
    (ищутся в HTML, чтобы учесть href ссылок; повторы ссылок в комментариях бота не учитываются - link_source)."""
    links = [link for _, text in reversed(comments) for link in reversed(pattern.findall(link_source(text)))]
    return list(dict.fromkeys(links))


def pr_links_in_comments(comments: list[tuple[dict, str]]) -> list[str]:
    """Ссылки на pull request в комментариях карточки, новые первыми."""
    return links_in_comments(comments, PR_LINK_RE)


def commit_evidence(item: WorkItem, history: History) -> str | None:
    """Чем подтверждено исправление коммитом (без pull request): связь в секции Development
    или ссылка в комментарии; None, если коммита нет."""
    if commits := linked_commits(item.relations):
        return f"коммит в секции Development: {len(commits)}"
    if links := links_in_comments(history.comments, COMMIT_LINK_RE):
        return f"ссылка на коммит в комментарии: {links[0]}"
    return None


def person_name(person: dict | None) -> str:
    """Имя человека из IdentityRef для текста промпта."""
    return (person or {}).get("displayName") or (person or {}).get("uniqueName") or "?"


def decision_notes(history: History) -> list[str]:
    """Комментарии карточки (кроме комментариев бота) и текст, который дописали в поля бага, с авторами."""
    notes = []
    for author, text in history.comments:
        text = html_to_text(text)
        if not text.startswith(COMMENT_PREFIX.strip()):
            notes.append(f"Комментарий ({person_name(author)}):\n{text}")
    notes += [f'Дописано в поле "{e.field}" ({person_name(e.author)}):\n{e.added}' for e in history.text_edits]
    return notes


def decision_explanation(item: WorkItem, history: History, column: str) -> tuple[str | None, str]:
    """(обоснование Claude, если кто-либо в комментарии или дополнении текста бага объяснил, почему баг
    не будет исправлен, иначе None; чего не хватает - для комментария в карточку).
    column - столбец, в который перенесли карточку."""
    notes = decision_notes(history)
    if not notes:
        return None, "в карточке нет комментариев и дополнений текста бага"
    prompt = DECISION_PROMPT.format(column=column, id=item.id, title=item.title,
                                    notes="\n\n".join(notes)[-MAX_NOTES:])
    res = ask_claude(Path(__file__).resolve().parent, prompt, DECISION_MODEL or bug_fixer.SLUG_MODEL, tools="",
                     max_turns=1)
    log.info("Карточка %s: оценка объяснения решения бага: %s", item.id, usage_summary(res))
    answer = res["result"]
    verdict, _, reason = answer.strip().partition("\n")
    reason = reason.strip() or verdict
    if re.sub(r"\W", "", verdict).upper() != "ДА":
        return None, f"в комментариях и дополнениях текста бага нет объяснения, почему баг не будет исправлен: {reason}"
    return f"объяснение в карточке: {reason}", ""


def mention(url: str, person: dict | None) -> str:
    """HTML упоминания человека в начале комментария карточки."""
    return mention_html(url, person) if person else "Ответственный не указан"


def addressee(history: History, column: str, closing: bool = False) -> dict | None:
    """Кому адресован комментарий о проблеме: при проверке закрытия (closing) - тому, кто перенес карточку
    в столбец column (если его не найти - последнему ответственному), иначе - последнему ответственному."""
    if closing:
        return history.moved_by(column) or history.last_assigned_to
    return history.last_assigned_to


def pull_requests(item: WorkItem, history: History) -> list[PullRequest]:
    """Pull request карточки: связанные в секции Development и по ссылкам из комментариев, без повторов.
    Ошибка получения связанного pull request прерывает проверку, а pull request по ссылке из комментария
    пропускается: ссылка может быть устаревшей или вести туда, куда нет доступа."""
    found = [get_pull_request(link, item.collection) for link in linked_pull_requests(item.relations)]
    for link in pr_links_in_comments(history.comments):
        try:
            found.append(get_pull_request(link, item.collection))
        except (RuntimeError, ValueError, requests.RequestException) as e:
            log.warning("Карточка %s: pull request из комментария пропущен: %s", item.id, e)
    return list({pr.url.lower(): pr for pr in found}.values())


def pr_list_html(prs: list[PullRequest]) -> str:
    """HTML списка pull request со ссылками и состояниями для комментария карточки."""
    return "<br>".join(f'- <a href="{html.escape(pr.url)}">{html.escape(pr.url)}</a> - '
                       f"{html.escape(PR_STATUSES.get(pr.status, pr.status or '?'))}" for pr in prs)


def unfinished_pr_comment(url: str, person: dict | None, prs: list[PullRequest], moved: str, column: str) -> str:
    """HTML комментария о незавершенных pull request карточки, перенесенной в столбец column, с упоминанием person."""
    return UNFINISHED_PR_COMMENT.format(person=mention(url, person), column=html.escape(column),
                                        prs=pr_list_html(prs), moved=html.escape(moved))


def missing_decision_comment(url: str, person: dict | None, column: str, missing: str,
                             abandoned: list[PullRequest], moved: str = "", closing: bool = False) -> str:
    """HTML комментария о том, что в карточке нет информации о решении бага, с упоминанием person.
    abandoned - отмененные pull request карточки (у нее нет других), moved - итог возврата карточки в Finalizing,
    closing - проверка закрытия (тогда в конце подсказка, как отключить проверку)."""
    check_tag = globals().get("CHECK_TAG")
    return MISSING_DECISION_COMMENT.format(
        person=mention(url, person), column=html.escape(column), explanation=html.escape(missing),
        abandoned=ABANDONED_PR_BLOCK.format(prs=pr_list_html(abandoned)) if abandoned else "",
        moved=f"<br>{html.escape(moved)}" if moved else "",
        override=CLOSED_OVERRIDE_HINT.format(column=html.escape(column), tag=html.escape(check_tag or ""),
                                             warning=html.escape(WARNING_TAG))
        if closing and check_tag else "")


@dataclass
class SolveEvidence:
    """Чем подтверждено решение бага: не отмененными pull request, коммитом или объяснением в карточке,
    почему баг не будет исправлен. Заполняется только первое найденное по этому порядку."""
    pull_requests: list[PullRequest] = field(default_factory=list)  # Не отмененные
    abandoned: list[PullRequest] = field(default_factory=list)  # Отмененные
    commit: str | None = None
    explanation: str | None = None
    missing: str = ""  # Почему не подошли комментарии и дополнения текста бага, если решение не подтверждено

    @property
    def found(self) -> bool:
        return bool(self.pull_requests or self.commit or self.explanation)

    def __str__(self) -> str:
        if self.pull_requests:
            return "pull request: " + ", ".join(f"{pr.url} ({pr.status})" for pr in self.pull_requests)
        return self.commit or self.explanation or ""


def get_solve_evidence(item: WorkItem, history: History, column: str) -> SolveEvidence:
    """Ищет подтверждение решения бага: pull request (не отмененные), затем коммит, затем объяснение в карточке
    (требует запроса к Claude). column - столбец, в который перенесли карточку."""
    prs = pull_requests(item, history)
    evidence = SolveEvidence(pull_requests=[pr for pr in prs if pr.status != "abandoned"],
                             abandoned=[pr for pr in prs if pr.status == "abandoned"])
    if evidence.pull_requests:
        return evidence
    evidence.commit = commit_evidence(item, history)
    if evidence.commit:
        return evidence
    evidence.explanation, evidence.missing = decision_explanation(item, history, column)
    return evidence


def mark_warning(item: WorkItem, url: str, present: bool) -> None:
    """Ставит или снимает тег WARNING_TAG, по которому карточка выделяется цветом на доске.
    Ошибка пишется в лог и проверку не прерывает."""
    try:
        if set_workitem_tag(url, WARNING_TAG, present):
            log.info("Карточка %s: тег %s %s", item.id, WARNING_TAG, "поставлен" if present else "снят")
    except (RuntimeError, requests.RequestException) as e:
        log.error("Карточка %s: %s", item.id, e)


def return_to_finalizing(item: WorkItem, url: str, column: str) -> str:
    """Возвращает карточку из столбца column в Finalizing; итог для комментария карточки.
    Ошибка переноса пишется в лог и проверку не прерывает."""
    try:
        log.info("Карточка %s: %s", item.id, move_to_board_column(url, FINALIZING_COLUMN, only_from=column))
        return f"Карточка возвращена в столбец {FINALIZING_COLUMN}."
    except Exception as e:
        log.error("Карточка %s: не удалось перенести в столбец %s: %s", item.id, FINALIZING_COLUMN, e)
        return f"Карточку не удалось вернуть в столбец {FINALIZING_COLUMN}."


def check_solve_evidence(item: WorkItem, url: str, history: History, column: str,
                         closing: bool = False) -> SolveEvidence:
    """Проверяет, что решение бага подтверждено (get_solve_evidence); если нет - добавляет в карточку комментарий
    о том, чего не хватает, и тег WARNING_TAG (а при проверке закрытия - closing - возвращает карточку
    в Finalizing), если подтверждено - снимает этот тег."""
    evidence = get_solve_evidence(item, history, column)
    if evidence.found:
        log.info("Карточка %s: решение бага подтверждено - %s", item.id, evidence)
        mark_warning(item, url, False)
        return evidence
    moved = return_to_finalizing(item, url, column) if closing else ""
    add_workitem_comment(url, missing_decision_comment(url, addressee(history, column, closing), column,
                                                       evidence.missing, evidence.abandoned, moved, closing))
    log.warning("Карточка %s: нет информации о решении бага (%s%s), в карточку добавлен комментарий", item.id,
                evidence.missing,
                f"; отменены pull request: {', '.join(pr.url for pr in evidence.abandoned)}" if evidence.abandoned
                else "")
    mark_warning(item, url, True)
    return evidence


def check_ready_for_testing(item: WorkItem, url: str, history: History, column: str, use_help: bool) -> str:
    """Проверяет, что в карточке есть информация о решении бага - pull request (не отмененный) или коммит,
    связанные в секции Development или по ссылке из комментария, либо объяснение в комментарии или тексте бага,
    почему баг не будет исправлен. Если ее нет, в карточку добавляется комментарий."""
    found = check_solve_evidence(item, url, history, column).found
    return STATUS_PASSED if found else NO_DECISION_STATUS


def backport_tags(tags) -> list[str]:
    """Теги бэкпорта (BACKPORT_TAGS), которые стоят на карточке; теги не различают регистр."""
    card_tags = {t.lower() for t in tags}
    return [t for t in BACKPORT_TAGS if t.lower() in card_tags]


def _check_backport(item: WorkItem, url: str, history: History, column: str) -> str | None:
    """Если на карточке стоит тег бэкпорта, закрыть ее нельзя: она возвращается из столбца column в Finalizing
    (тогда запустится бэкпорт), а в нее добавляется комментарий. Возвращает итог для STATUS_HEADER или None,
    если тегов бэкпорта нет."""
    tags = backport_tags(item.tags)
    if not tags:
        return None
    moved = return_to_finalizing(item, url, column)
    add_workitem_comment(url, BACKPORT_REQUIRED_COMMENT.format(
        person=mention(url, addressee(history, column, closing=True)),
        tags=html.escape(f"стоит тег {tags[0]}" if len(tags) == 1 else "стоят теги " + " и ".join(tags)),
        column=html.escape(FINALIZING_COLUMN), moved=html.escape(moved)))
    log.warning("Карточка %s: закрыта с тегом %s, в карточку добавлен комментарий", item.id, ", ".join(tags))
    return f"{NEEDS_BACKPORT_STATUS} (тег {', '.join(tags)})"


def check_closing(item: WorkItem, url: str, history: History, column: str, use_help: bool) -> str:
    """Проверка закрытия бага: если на карточке стоит тег бэкпорта (BACKPORT_TAGS), она возвращается в Finalizing,
    где запустится бэкпорт, а в нее добавляется комментарий. Иначе - проверка, что ее pull request завершены
    (отмененные не учитываются), а если их нет или все отменены - что баг исправлен коммитом или в карточке
    объяснено, почему баг не будет исправлен. Если pull request не завершены или нет ни pull request, ни коммита,
    ни объяснения, карточка возвращается в Finalizing, а в нее добавляется комментарий."""
    if (status := _check_backport(item, url, history, column)) is not None:
        return status
    evidence = check_solve_evidence(item, url, history, column, closing=True)
    if not evidence.found:
        return NO_DECISION_STATUS
    unfinished = [pr for pr in evidence.pull_requests if pr.status != "completed"]
    if not unfinished:
        return STATUS_PASSED
    moved = return_to_finalizing(item, url, column)
    add_workitem_comment(url, unfinished_pr_comment(url, addressee(history, column, closing=True), unfinished, moved,
                                                    column))
    log.warning("Карточка %s: pull request не завершены (%s), в карточку добавлен комментарий", item.id,
                ", ".join(f"{pr.url} ({pr.status})" for pr in unfinished))
    return "не завершены pull request: " + ", ".join(
        f"{pr.url} ({PR_STATUSES.get(pr.status, pr.status or '?')})" for pr in unfinished)


# Проверки, которые можно назначить столбцам доски в секции "columns" config.json: имя -> проверка (Check).
# Проверки идут в фоне, по одной за раз.
CHECKS: dict[str, Check] = {
    "check_bug_description": check_bug_description,
    "check_ready_for_testing": check_ready_for_testing,
    "check_closing": check_closing,
}
