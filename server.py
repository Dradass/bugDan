"""HTTP-сервер для service hook TFS: исправляет баг, User Story или Task (bug_fixer.fix_bug), когда на карточке
оказываются тег AIFix и тег репозитория. Теги репозиториев, пути до них, необязательные файлы правил Claude (один или несколько),
ветки по умолчанию и хосты TFS, на которые разрешены запросы, задаются в config.json:
{"tfs_hosts": ["<хост>"], "tags": {"<тег>": {"repo": "<путь>", "rule": "<файл правила>" или ["<файл правила>", ...], "default_branch": "<ветка>"}}}.

Подписка в TFS: Project Settings -> Service hooks -> Web Hooks, событие "Work item updated",
фильтры: тег AIFix, измененное поле Tags. Тег репозитория проверяет сервер.

Endpoint /check-work-item принимает то же событие для измененного поля Board Column или Tags: для карточек бага
(с тегом AICheck, если задан board_checker.CHECK_TAG), перенесенных в другой столбец или на которые только что поставили AICheck,
выполняет действия столбца карточки из секции "columns" config.json: {"<столбец>": "<действие>" или ["<действие>", ...]}
или {"<столбец>": {"actions": ..., "use_help": true}} - тогда проверки столбца используют справку по продукту.
Действия - проверки бага (board_checker.CHECKS: check_bug_description, check_ready_for_testing, check_closing),
исправление (fix) и бэкпорт (backport): если на карточке бага стоит тег AIBackport или Backport и ее переносят
в столбец с действием backport (или ставят тег на карточку в таком столбце), изменения ее pull request или коммита
переносятся в ветки версий из "backport_branches" репозитория в config.json.
    python server.py [--config config.json]
"""
import argparse, base64, hmac, html, json, logging, os, queue, re, threading, traceback
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

import backport
from backport import BACKPORT_TAGS
import board_checker
from board_checker import WARNING_TAG
import bug_fixer
from bug_fixer import FIX_TAG, REPO_LOCK, CardComment, FixSkipped, claude_version, find_claude, fix_bug, use_models
from tfs import allow_hosts, host_allowed, set_workitem_tag

HERE = Path(__file__).resolve().parent
HOST, PORT = "0.0.0.0", 8080
HOOK_PATH = "/propose-fix"  # Путь, на который TFS отправляет события
CHECK_PATH = "/check-work-item"  # Путь, на который TFS отправляет события переноса карточки по доске
FIX_TYPES = {"bug", "user story", "task"}  # Типы карточек, которые исправляются по тегу AIFix
CHECK_TYPES = {"bug"}  # Типы карточек, которые проверяются при переносе по доске (тег AICheck)
CHECK_TAG = getattr(board_checker, "CHECK_TAG", None)  # Пустой или не задан - проверяются все баги
TRIGGER_TAG = FIX_TAG  # Тег, по которому срабатывает подписка TFS (AIFix)
DEFAULT_CONFIG = HERE / "config.json"  # Конфиг с тегами репозиториев (--config)
LOG_DIR = HERE / "logs"
FIX_LOG_DIR = LOG_DIR / "fix_logs"  # Логи исправлений, по файлу на запуск
SERVER_LOG_DIR = LOG_DIR / "server"  # Общий лог сервера, по файлу на день
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"  # Дата и время в начале каждой строки логов
MAX_ATTACHMENT_BODY_SIZE = 5 * 1024 * 1024
GUID_RE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
DUPLICATE_PARAM ="allow-duplicate"  # ?allow-duplicate=1 в URL: создать новую ветку, даже если ветка бага уже есть
# Действия для столбцов доски в секции "columns" конфига, кроме проверок board_checker.CHECKS:
# бэкпорт (backport.py) и исправление в репозиториях тегов карточки
BACKPORT_ACTION, FIX_ACTION = "backport", "fix"

log = logging.getLogger("bugdan")


def parse_tags(value) -> set[str]:
    """Теги из поля System.Tags ("a; b; AIFix"). Теги в TFS не различают регистр."""
    return {t.strip().lower() for t in (value or "").split(";") if t.strip()}


def get_changed_tags(fields: dict) -> tuple[set[str], set[str]] | None:
    """Теги до и после этого изменения карточки (resource.fields события workitem.updated);
    None, если теги не менялись."""
    change = fields.get("System.Tags")
    if not isinstance(change, dict):
        return None
    # Когда тегов не было или их все удалили, oldValue / newValue в событии отсутствуют.
    return parse_tags(change.get("oldValue")), parse_tags(change.get("newValue"))


def get_triggered_tags(fields: dict, repos_tags: set[str]) -> tuple[list[str], str | None]:
    """Теги репозиториев, по которым нужно запустить исправление, и причина пропуска, если таких нет.
    Запуск по тегу репозитория - когда в этом изменении на карточке впервые оказались он и AIFix
    (неважно, какой из них поставлен последним)."""
    changed_tags = get_changed_tags(fields)
    if changed_tags is None:
        return [], "теги не менялись"
    old_tags, new_tags = changed_tags
    trigger_tag = TRIGGER_TAG.lower()
    if trigger_tag not in new_tags:
        return [], f"нет тега {trigger_tag}"
    matched_tags = sorted(repos_tags & new_tags)
    if not matched_tags:
        return [], "нет ни одного из тегов " + ", ".join(sorted(repos_tags))
    # Проверить, что среди новых тегов, отличных от старых, есть тот, на который должно запускаться исправление бага.
    tags = [t for t in matched_tags if not {trigger_tag, t} <= old_tags]
    if not tags:
        return [], f"теги {trigger_tag}, " + ", ".join(matched_tags) + " стояли и до изменения"
    return tags, None


def get_bug_url(resource: dict) -> str:
    """Ссылка на карточку вида <коллекция>/<проект>/_workitems/edit/<id>, которую понимает bug_fixer."""
    # resource.url: <коллекция>/_apis/wit/workItems/<id>/updates/<n>, но TFS может добавить
    # к коллекции id или имя проекта: <коллекция>/<проект>/_apis/...
    collection = resource["url"].split("/_apis/", 1)[0]
    project = resource["revision"]["fields"]["System.TeamProject"]
    head, _, last = collection.rpartition("/")
    if GUID_RE.fullmatch(last) or unquote(last).lower() == project.lower():
        collection = head
    return f"{collection}/{quote(project)}/_workitems/edit/{resource['workItemId']}"


def get_item_type(resource: dict) -> str:
    """Тип карточки (System.WorkItemType) из resource события."""
    return ((resource.get("revision") or {}).get("fields") or {}).get("System.WorkItemType", "")


def get_bug_resource(event_properties: dict, types: set[str] | None = None) -> tuple[dict, str | None]:
    """resource события изменения карточки и причина пропуска, если событие не обрабатывается.
    types - допустимые типы карточек в нижнем регистре; None - тип не проверяется."""
    if event_properties.get("eventType") != "workitem.updated":
        return {}, f"событие {event_properties.get('eventType')!r} не обрабатывается"
    resource = event_properties.get("resource") or {}
    if types is not None and get_item_type(resource).lower() not in types:
        return {}, f"тип карточки {get_item_type(resource)!r} не обрабатывается"
    return resource, None


def get_event_item_id(event_properties: dict):
    """Номер карточки из события для логов; None, если его в событии нет."""
    return (event_properties.get("resource") or {}).get("workItemId")


def get_bug_id_by_url(resource: dict) -> tuple[int | None, str, str | None]:
    """(номер карточки, ссылка, None) или (None, "", причина пропуска), если в событии нет данных карточки."""
    try:
        bug_id, url = int(resource["workItemId"]), get_bug_url(resource)
    except (KeyError, TypeError, ValueError) as e:
        return None, "", f"в событии нет данных карточки: {e!r}"
    if not host_allowed(url):
        log.warning("Карточка %s: событие со ссылкой на хост вне tfs_hosts пропущено: %s", bug_id, url)
        return None, "", "хост карточки не входит в tfs_hosts"
    return bug_id, url, None


def select_bug(event_properties: dict, repos_tags: set[str]) -> tuple[int | None, str, list[str]]:
    """Возвращает (номер карточки, ссылка, теги репозиториев), если событие должно запустить исправление,
    иначе (None, причина пропуска, [])."""
    resource, error_text = get_bug_resource(event_properties)
    if error_text:
        return None, error_text, []
    tags, error_text = get_triggered_tags(resource.get("fields") or {}, repos_tags)
    if error_text:
        return None, error_text, []
    # Тип проверяется после тегов, чтобы предупреждать только о карточках, на которые действительно поставили AIFix.
    item_type = get_item_type(resource)
    if item_type.lower() not in FIX_TYPES:
        error_text = f"неподдерживаемый тип Work Item {item_type!r}"
        log.warning("Карточка %s: тег %s поставлен на %s, обрабатываются только: %s", resource.get("workItemId"),
                    TRIGGER_TAG, error_text, ", ".join(sorted(FIX_TYPES)))
        return None, error_text, []
    bug_id, url, error_text = get_bug_id_by_url(resource)
    if error_text:
        return None, error_text, []
    return bug_id, url, tags


def select_column_move(event: dict, tag: str | None = CHECK_TAG) -> tuple[int | None, str, str, set[str]]:
    """Возвращает (номер карточки, ссылка, столбец доски, теги карточки), если карточку с тегом tag (AICheck)
    перенесли в другой столбец или на карточку поставили тег tag (тогда берется столбец, в котором она стоит),
    иначе (None, причина пропуска, "", set()). Пустой tag - тег не нужен, срабатывает только перенос."""
    resource, error_text = get_bug_resource(event, CHECK_TYPES)
    if error_text:
        return None, error_text, "", set()
    fields = resource.get("fields") or {}
    revision = (resource.get("revision") or {}).get("fields") or {}
    tags = parse_tags(revision.get("System.Tags"))
    tag = (tag or "").lower()
    if tag and tag not in tags:
        return None, f"нет тега {tag}", "", set()
    change = fields.get("System.BoardColumn")
    column = change.get("newValue") if isinstance(change, dict) else None
    if not column:
        if not tag:
            return None, "столбец доски не менялся", "", set()
        changed_tags = get_changed_tags(fields)
        if changed_tags is None or tag in changed_tags[0]:
            return None, f"столбец доски не менялся, тег {tag} не ставился", "", set()
        column = revision.get("System.BoardColumn")
        if not column:
            return None, f"тег {tag} поставлен, но карточка не на доске", "", set()
    bug_id, url, error_text = get_bug_id_by_url(resource)
    if error_text:
        return None, error_text, "", set()
    return bug_id, url, column, tags


def read_rule(path: Path) -> str:
    """Текст файла с правилом написания кода для Claude."""
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError) as e:
        raise SystemExit(f"Не удалось прочитать файл правила {path}: {e}")


def read_tfs_hosts(path: Path) -> list[str]:
    """Хосты TFS из секции "tfs_hosts" конфига: только на них отправляются запросы с учетными данными."""
    try:
        hosts = json.loads(path.read_text(encoding="utf-8-sig")).get("tfs_hosts")
    except (OSError, ValueError, AttributeError) as e:
        raise SystemExit(f"Не удалось прочитать tfs_hosts из {path}: {e!r}")
    if (not isinstance(hosts, list) or not hosts
            or not all(isinstance(h, str) and re.fullmatch(r"[\w.-]+", h.strip()) for h in hosts)):
        raise SystemExit(f'В {path} нужна секция "tfs_hosts" - непустой список хостов TFS без схемы, порта и пути, '
                         'например ["tfs.example.com"]')
    return [h.strip().lower() for h in hosts]


class TimestampFormatter(logging.Formatter):
    """Ставит дату и время в начало каждой строки записи, в том числе строк traceback."""

    def __init__(self):
        super().__init__("%(levelname)s %(message)s")

    def format(self, record):
        stamp = datetime.fromtimestamp(record.created).strftime(TIME_FORMAT)
        return "\n".join(f"{stamp} {line}" for line in super().format(record).splitlines())


class DailyFileHandler(logging.FileHandler):
    """Пишет лог в <папка>/<ГГГГ-ММ-ДД>.log: каждый день в отдельный файл."""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.directory, self.day = directory, date.today()
        super().__init__(self._path(self.day), encoding="utf-8")

    def _path(self, day: date) -> Path:
        return self.directory / f"{day:%Y-%m-%d}.log"

    def emit(self, record):
        # emit вызывается под блокировкой обработчика, поэтому смена файла не пересекается с записью из других потоков.
        day = datetime.fromtimestamp(record.created).date()
        if day != self.day:
            if self.stream:
                self.stream.close()
                self.stream = None  # FileHandler откроет новый файл при записи
            self.day, self.baseFilename = day, str(self._path(day))
        super().emit(record)


class TimestampWriter:
    """Файл для redirect_stdout: в начало каждой строки ставит дату и время, когда она начала выводиться."""

    def __init__(self, f):
        self.f, self.line_start = f, True

    def write(self, text: str) -> int:
        for line in text.splitlines(keepends=True):
            if self.line_start:
                self.f.write(f"{datetime.now():{TIME_FORMAT}} ")
            self.f.write(line)
            self.line_start = line.endswith("\n")
        self.f.flush()  # Лог запуска можно смотреть, пока он идет
        return len(text)

    def flush(self):
        self.f.flush()


class Repo(NamedTuple):
    path: Path  # Путь до репозитория решения
    rules: tuple[Path, ...]  # Файлы с правилами написания кода для Claude; пусто - без правил
    rule_text: str | None  # Текст правил, прочитанный при запуске сервера; None - без правил
    default_branch: str | None  # Базовая ветка, если в карточке и ее родителе ветка не найдена; None - не задана
    backport_branches: tuple[str, ...] = ()  # Ветки версий для бэкпорта по тегу AIBackport или Backport


def read_repos(path: Path) -> dict[str, Repo]:
    """Репозитории по тегам (в нижнем регистре) из секции "tags" конфига:
    {"<тег>": {"repo": "<путь>", "rule": "<файл правила>" или ["<файл правила>", ...] - необязательно,
    "default_branch": "<ветка, необязательно>", "backport_branches": ["<ветка версии>", ...] - необязательно}}.
    Относительные пути до файлов правил считаются от папки конфига, тексты правил объединяются по порядку.
    Если ветка не задана - None."""
    try:
        tags = json.loads(path.read_text(encoding="utf-8-sig"))["tags"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"Не удалось прочитать теги репозиториев из {path}: {e!r}")
    if not isinstance(tags, dict) or not tags:
        raise SystemExit(f'В {path} секция "tags" должна быть непустым словарем {{"<тег>": {{"repo": "<путь>"}}}}')
    repos = {}
    for tag, item in tags.items():
        key = tag.strip().lower()
        if (not key or ";" in key
                or key in {t.lower() for t in (TRIGGER_TAG, CHECK_TAG, WARNING_TAG, *BACKPORT_TAGS) if t}
                or key in repos):
            raise SystemExit(f"В {path} недопустимый или повторяющийся тег {tag!r}")
        if not isinstance(item, dict):
            raise SystemExit(f'В {path} для тега {tag!r} нужен словарь {{"repo": "<путь>", "rule": "<файл правила>"}}')
        repo = item.get("repo")
        if not isinstance(repo, str) or not Path(repo).is_dir():
            raise SystemExit(f'В {path} для тега {tag!r} в "repo" указан несуществующий путь {repo!r}')
        rules = item.get("rule") or []
        if isinstance(rules, str):
            rules = [rules]
        if not isinstance(rules, list) or not all(isinstance(r, str) and r.strip() for r in rules):
            raise SystemExit(f'В {path} для тега {tag!r} в "rule" должен быть путь до файла или список путей')
        rules = tuple(dict.fromkeys((path.parent / r.strip()).resolve() for r in rules))
        rule_text = "\n\n".join(text for text in map(read_rule, rules) if text) or None
        branch = item.get("default_branch") or None
        if branch is not None:
            if not isinstance(branch, str) or not branch.strip():
                raise SystemExit(f'В {path} для тега {tag!r} в "default_branch" должно быть имя ветки')
            branch = branch.strip().removeprefix("refs/heads/")
        backport_branches = item.get("backport_branches") or []
        if not isinstance(backport_branches, list) or not all(isinstance(b, str) and b.strip()
                                                              for b in backport_branches):
            raise SystemExit(f'В {path} для тега {tag!r} в "backport_branches" должен быть список имен веток')
        backport_branches = tuple(dict.fromkeys(b.strip().removeprefix("refs/heads/") for b in backport_branches))
        repos[key] = Repo(Path(repo), rules, rule_text, branch, backport_branches)
    return repos


class Column(NamedTuple):
    """Настройка столбца доски из секции "columns" конфига."""
    actions: tuple[str, ...] = ()  # Действия при переносе в столбец, по порядку
    use_help: bool = False  # Использовать ли в проверках столбца справку по продукту


def read_columns(path: Path) -> dict[str, Column]:
    """Настройки столбцов доски из секции "columns" конфига: {"<столбец>": <действия>} или
    {"<столбец>": {"actions": <действия>, "use_help": true/false}}, где <действия> - "<действие>" или ["<действие>", ...].
    Действия - проверки board_checker.CHECKS, BACKPORT_ACTION и FIX_ACTION; повторы убираются. "use_help" - использовать
    ли в проверках столбца справку по продукту, по умолчанию false. Имена столбцов не различают регистр.
    Если секции нет, при переносе карточек по доске ничего не выполняется."""
    try:
        columns = json.loads(path.read_text(encoding="utf-8-sig")).get("columns") or {}
    except (OSError, ValueError, AttributeError) as e:
        raise SystemExit(f"Не удалось прочитать columns из {path}: {e!r}")
    if not isinstance(columns, dict):
        raise SystemExit(f'В {path} секция "columns" должна быть словарем {{"<столбец>": "<действие>"}}')
    known = [*board_checker.CHECKS, BACKPORT_ACTION, FIX_ACTION]
    result = {}
    for column, settings in columns.items():
        name = column.strip()
        if not name or name.lower() in {c.lower() for c in result}:
            raise SystemExit(f'В {path} в "columns" пустой или повторяющийся столбец {column!r}')
        if not isinstance(settings, dict):
            settings = {"actions": settings}
        if extra := set(settings) - {"actions", "use_help"}:
            raise SystemExit(f'В {path} для столбца {column!r} неизвестные настройки: {", ".join(sorted(extra))}; '
                             'допустимы: actions, use_help')
        actions, use_help = settings.get("actions"), settings.get("use_help", False)
        if isinstance(actions, str):
            actions = [actions]
        if not isinstance(actions, list) or not all(isinstance(a, str) for a in actions):
            raise SystemExit(f'В {path} для столбца {column!r} в "columns" должно быть действие или список действий')
        actions = tuple(dict.fromkeys(a.strip() for a in actions))
        if unknown := [a for a in actions if a not in known]:
            raise SystemExit(f'В {path} для столбца {column!r} неизвестные действия: {", ".join(map(repr, unknown))}; '
                             f'допустимы: {", ".join(known)}')
        if not isinstance(use_help, bool):
            raise SystemExit(f'В {path} для столбца {column!r} в "use_help" должно быть true или false')
        result[name] = Column(actions, use_help)
    return result


def column_settings(columns: dict[str, Column], column: str) -> Column:
    """Настройка столбца column (без учета регистра); без действий, если столбца нет в конфиге."""
    return next((c for name, c in columns.items() if name.lower() == column.strip().lower()), Column())


START_COMMENT = "Исправление запущено по тегу AIFix (репозиторий {tag})."  # Комментарий о начале работы
ERROR_COMMENT_LIMIT = 2000  # Сколько символов текста ошибки попадает в комментарий карточки


def error_comment(error: str) -> str:
    """HTML дополнения комментария карточки об ошибке исправления."""
    if len(error) > ERROR_COMMENT_LIMIT:
        error = error[:ERROR_COMMENT_LIMIT].rstrip() + " [...обрезано]"
    return "<b>Ошибка:</b><br>" + "<br>".join(html.escape(line) for line in error.strip().splitlines())


def remove_fix_tag(bug_id: int, url: str):
    """Снимает с карточки тег AIFix после обработки, чтобы его можно было поставить снова для повторного запуска.
    Ошибка только пишется в лог."""
    try:
        if set_workitem_tag(url, TRIGGER_TAG, present=False):
            log.info("Карточка %s: тег %s снят", bug_id, TRIGGER_TAG)
    except Exception as e:
        log.warning("Карточка %s: не удалось снять тег %s: %s", bug_id, TRIGGER_TAG, e)


class Runner:
    """Очередь исправлений: по одному за раз, чтобы параллельные git fetch не мешали друг другу в одном репозитории."""

    def __init__(self, repos: dict[str, Repo], log_dir: Path):
        self.repos, self.log_dir = repos, log_dir
        self.jobs: queue.Queue[tuple[int, str, str, bool, bool]] = queue.Queue()
        self.pending: dict[tuple[int, str], bool] = {}  # (карточка, тег) -> запуск по тегу AIFix
        self.lock = threading.Lock()
        threading.Thread(target=self._work, daemon=True).start()

    def submit(self, bug_id: int, url: str, tag: str, allow_duplicate: bool = False,
               require_branch: bool = False, by_fix_tag: bool = False) -> bool:
        """Ставит карточку в очередь на исправление в репозитории тега; False, если она уже ждет
        или обрабатывается в этом репозитории (повтор события). require_branch - не исправлять,
        если в карточке не указана ветка (иначе берется ветка репозитория по умолчанию).
        by_fix_tag - запуск по тегу AIFix: после обработки тег снимается с карточки."""
        with self.lock:
            if (bug_id, tag) in self.pending:
                self.pending[(bug_id, tag)] |= by_fix_tag  # AIFix снимется и после уже идущего запуска
                return False
            self.pending[(bug_id, tag)] = by_fix_tag
        self.jobs.put((bug_id, url, tag, allow_duplicate, require_branch))
        return True

    def _work(self):
        while True:
            bug_id, url, tag, allow_duplicate, require_branch = self.jobs.get()
            with self.lock:
                by_fix_tag = self.pending[(bug_id, tag)]
            try:
                self._run(bug_id, url, tag, allow_duplicate, require_branch, by_fix_tag)
            except Exception:
                log.exception("Карточка %s (%s): ошибка запуска", bug_id, tag)
            finally:
                with self.lock:
                    by_fix_tag = self.pending.pop((bug_id, tag))
                    # Если AIFix запустил исправление в нескольких репозиториях, тег снимается после последнего.
                    last = not any(fix for (b, _), fix in self.pending.items() if b == bug_id)
            if by_fix_tag and last:
                remove_fix_tag(bug_id, url)

    def _run(self, bug_id: int, url: str, tag: str, allow_duplicate: bool, require_branch: bool, by_fix_tag: bool):
        """Исправление карточки в репозитории тега. При запуске по AIFix в карточку добавляется комментарий
        о начале работы, а итог или ошибка дописываются в него."""
        repo = self.repos[tag]
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_file = self.log_dir / f"{bug_id}-{tag}-{datetime.now():%Y%m%d-%H%M%S}.log"
        log.info("Карточка %s (%s): запуск в %s, лог %s", bug_id, tag, repo.path, log_file)
        # Вывод bug_fixer (print) пишется в лог запуска. Запуски идут по одному, поэтому подмена stdout не мешает другим.
        with log_file.open("w", encoding="utf-8") as f, redirect_stdout(out := TimestampWriter(f)), redirect_stderr(out):
            print(f"bug-url: {url}\ntag: {tag}\nrepo-path: {repo.path}\nallow-duplicate: {allow_duplicate}\n"
                  f"claude-rules: {', '.join(map(str, repo.rules)) or '-'}\ndefault-branch: {repo.default_branch or '-'}\n"
                  f"require-branch: {require_branch}\n")
            comment = CardComment(url)
            if by_fix_tag:
                try:
                    comment.start(START_COMMENT.format(tag=html.escape(tag)))
                except Exception as e:
                    print(f"Внимание: {e}")
            try:
                with REPO_LOCK:
                    fix_bug(url, str(repo.path), allow_duplicate, repo.rule_text, repo.default_branch, require_branch,
                            comment)
                error = skipped = None
            except FixSkipped as e:
                error, skipped = None, str(e)
                print(f"Исправление пропущено: {skipped}")
            except SystemExit as e:  # bug_fixer сообщает об ошибке через sys.exit("текст")
                error, skipped = str(e.code), None
                print(error)
            except Exception as e:
                error, skipped = f"{type(e).__name__}: {e}", None
                print(traceback.format_exc())
            if error and comment.id is not None:  # Ошибка дописывается только в комментарий о начале работы
                try:
                    comment.add(error_comment(error))
                except Exception as e:
                    print(f"Внимание: {e}")
        if skipped:
            log.warning("Карточка %s (%s): исправление пропущено, %s", bug_id, tag, skipped)
        elif error:
            log.error("Карточка %s (%s): ошибка, подробности в %s", bug_id, tag, log_file)
        else:
            log.info("Карточка %s (%s): готово", bug_id, tag)


class HookServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, cfg, runner: Runner):
        super().__init__(address, HookHandler)
        self.cfg, self.runner = cfg, runner


class HookHandler(BaseHTTPRequestHandler):
    server: HookServer

    def do_GET(self):
        if handler := self.get_handler_by_route({"/health": self.health}):
            handler()

    def do_POST(self):
        """Общие проверки POST-запросов; обработчик endpoint получает разобранное JSON-тело."""
        handler = self.get_handler_by_route({HOOK_PATH: self.propose_fix, CHECK_PATH: self.check_work_item})
        if handler is None:
            return
        if not self.authorized():
            return self.reply(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Basic realm="bugDan"'})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_ATTACHMENT_BODY_SIZE:
            return self.reply(413, {"error": "payload too large"})
        try:
            # Словарь с данными от хука TFS. Парсится строка вида: '"eventType": "workitem.updated", "resource": {"workItemId": 12345, ...}'
            parsed_body = json.loads(self.rfile.read(length))
        except ValueError:
            return self.reply(400, {"error": "invalid json"})
        handler(parsed_body)

    def get_handler_by_route(self, endpoints: dict):
        """Обработчик endpoint по пути запроса (без query string); для неизвестного пути отвечает 404 и возвращает None."""
        handler = endpoints.get(urlsplit(self.path).path)
        if handler is None:
            self.reply(404, {"error": "not found"})
        return handler

    def health(self):
        self.reply(200, {"status": "ok", "queued": self.server.runner.jobs.qsize()})

    def propose_fix(self, event_properties: dict):
        """Событие service hook TFS: ставит карточку в очередь на исправление."""
        bug_id, error_text, tags = select_bug(event_properties, set(self.server.runner.repos))
        if bug_id is None:
            log.debug("Карточка %s: событие пропущено: %s", get_event_item_id(event_properties), error_text)
            return self.reply(200, {"status": "ignored", "reason": error_text})
        allow_duplicate = self.query_flag(DUPLICATE_PARAM)
        queued = self.queue_fix(bug_id, error_text, tags, allow_duplicate, by_fix_tag=True)
        if not queued:
            return self.reply(200, {"status": "duplicate", "bug": bug_id, "tags": tags})
        # TFS ждет ответ недолго и повторяет запрос при ошибке, поэтому отвечаем сразу, а исправление идет в фоне.
        self.reply(202, {"status": "queued", "bug": bug_id, "tags": queued, DUPLICATE_PARAM: allow_duplicate})

    def check_work_item(self, event: dict):
        """Событие service hook TFS о переносе карточки по доске: действия столбца, в который ее перенесли
        ("columns" в config.json) - проверки бага (board_checker) и исправление, а для карточки с тегом
        AIBackport или Backport - бэкпорт (backport)."""
        backport_id = self.queue_backport(event)
        bug_id, detail, column, card_tags = select_column_move(event)
        if bug_id is None:
            if backport_id is not None:
                return self.reply(200, {"status": "processed", "bug": backport_id, "backport": True})
            log.debug("Карточка %s: событие пропущено: %s", get_event_item_id(event), detail)
            return self.reply(200, {"status": "ignored", "reason": detail})
        settings = column_settings(self.server.cfg.columns, column)
        actions = settings.actions
        checks = [a for a in actions if a in board_checker.CHECKS]
        if checks:
            board_checker.submit_checks(bug_id, detail, column, checks, settings.use_help)
        if FIX_ACTION in actions:
            self.fix_on_move(bug_id, detail, column, card_tags)
        if not checks and FIX_ACTION not in actions and backport_id is None:
            log.debug("Карточка %s перенесена в столбец %s, для него действий нет", bug_id, column)
            return self.reply(200, {"status": "ignored", "reason": f"столбец {column!r} не обрабатывается"})
        self.reply(200, {"status": "processed", "bug": bug_id, "column": column, "backport": backport_id is not None})

    def fix_on_move(self, bug_id: int, url: str, column: str, card_tags: set[str]):
        """Действие FIX_ACTION: исправление в репозиториях тегов, которые стоят на карточке."""
        repo_tags = set(self.server.runner.repos)
        tags = sorted(repo_tags & card_tags)
        if not tags:
            log.warning("Карточка %s перенесена в %s, но на ней нет ни одного из тегов репозиториев: %s",
                        bug_id, column, ", ".join(sorted(repo_tags)))
        # Без ветки в карточке исправление по AICheck не запускается, ветка по умолчанию не берется.
        self.queue_fix(bug_id, url, tags, self.query_flag(DUPLICATE_PARAM), require_branch=True)

    def queue_backport(self, event: dict) -> int | None:
        """Ставит в очередь бэкпорт, если карточку с тегом AIBackport или Backport перенесли в столбец с действием
        BACKPORT_ACTION или поставили один из этих тегов на карточку в таком столбце; возвращает номер карточки
        или None, если бэкпорт не нужен."""
        for tag in BACKPORT_TAGS:
            bug_id, detail, column, _ = select_column_move(event, tag)
            if bug_id is not None and BACKPORT_ACTION in column_settings(self.server.cfg.columns, column).actions:
                break
        else:
            return None
        if backport.submit(bug_id, detail, column, self.server.runner.repos):
            log.info("Карточка %s: бэкпорт поставлен в очередь", bug_id)
        else:
            log.info("Карточка %s: бэкпорт уже в очереди, повтор события пропущен", bug_id)
        return bug_id

    def queue_fix(self, bug_id: int, url: str, tags: list[str], allow_duplicate: bool,
                  require_branch: bool = False, by_fix_tag: bool = False) -> list[str]:
        """Ставит карточку в очередь на исправление в репозиториях тегов; возвращает теги, по которым поставлена."""
        queued = []
        for tag in tags:
            if not self.server.runner.submit(bug_id, url, tag, allow_duplicate, require_branch, by_fix_tag):
                log.info("Карточка %s (%s) уже в очереди, повтор события пропущен", bug_id, tag)
                continue
            queued.append(tag)
            log.info("Карточка %s (%s) поставлена в очередь%s: %s", bug_id, tag,
                     " (разрешен дубликат ветки)" if allow_duplicate else "", url)
        return queued

    def query_flag(self, name: str) -> bool:
        """Логический параметр query string: ?name, ?name=1, ?name=true или ?name=yes."""
        values = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get(name)
        return bool(values) and values[-1].strip().lower() in {"", "1", "true", "yes"}

    def authorized(self) -> bool:
        user, password = self.server.cfg.credentials
        if not password:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            given = base64.b64decode(header[6:], validate=True)
        except ValueError:
            return False
        return hmac.compare_digest(given, f"{user}:{password}".encode("utf-8"))

    def reply(self, code: int, body: dict, headers: dict | None = None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                   help=f"Путь до конфига с тегами репозиториев (по умолчанию {DEFAULT_CONFIG.name} рядом с server.py)")
    p.add_argument("--verbose", action="store_true", help="Писать в лог пропущенные события и HTTP-запросы")
    p.add_argument("--model", help=f"Модель для исправления и оценки описания бага (по умолчанию {bug_fixer.MODEL}); "
                                   "с --model-url - имя модели на ее сервере")
    p.add_argument("--slug-model", help=f"Модель для имени ветки и оценки объяснения ответственного (по умолчанию "
                                        f"{bug_fixer.SLUG_MODEL}, с --model-url - как --model)")
    p.add_argument("--model-url", help="Адрес своего сервера модели с Anthropic Messages API вместо Claude, например "
                                       "прокси LiteLLM http://127.0.0.1:4000; нужны --model и --model-key")
    p.add_argument("--model-key", help="Ключ своего сервера модели (master_key прокси LiteLLM) для --model-url")
    cfg = p.parse_args()
    if cfg.model_url and not (cfg.model and cfg.model_key):
        p.error("с --model-url нужно указать --model и --model-key")
    use_models(cfg.model, cfg.slug_model, cfg.model_url, cfg.model_key)
    repos = read_repos(cfg.config.resolve())
    tfs_hosts = read_tfs_hosts(cfg.config.resolve())
    cfg.columns = read_columns(cfg.config.resolve())
    allow_hosts(tfs_hosts)
    cfg.credentials = os.environ.get("BUGDAN_HOOK_USER", ""), os.environ.get("BUGDAN_HOOK_PASSWORD", "")

    # Консоль службы Windows пишет в кодировке ANSI, поэтому основной лог дублируется в файл в UTF-8.
    handlers = [logging.StreamHandler(), DailyFileHandler(SERVER_LOG_DIR)]
    for handler in handlers:
        handler.setFormatter(TimestampFormatter())
    logging.basicConfig(level=logging.DEBUG if cfg.verbose else logging.INFO, handlers=handlers)
    if not cfg.credentials[1]:
        log.warning("BUGDAN_HOOK_PASSWORD не задан: запросы принимаются без проверки Basic-аутентификации")
    try:
        claude = find_claude()
        log.info("Claude Code CLI: %s, версия %s", claude, claude_version())
        log.info("Модели: %s, %s (короткие запросы), сервер: %s", bug_fixer.MODEL, bug_fixer.SLUG_MODEL,
                 cfg.model_url or "Anthropic")
    except SystemExit as e:
        log.error("%s", e.code)
        raise
    if Path(claude).suffix.lower() in (".cmd", ".bat"):
        log.warning("claude запускается через %s, его аргументы разбирает cmd.exe: надежнее задать в CLAUDE_BIN "
                    "путь до claude.exe", Path(claude).name)

    server = HookServer((HOST, PORT), cfg, Runner(repos, FIX_LOG_DIR))
    log.info("Жду события на http://%s:%s%s и %s, теги %s, %s и теги репозиториев: %s", HOST, PORT, HOOK_PATH,
             CHECK_PATH, TRIGGER_TAG, CHECK_TAG or "проверка всех багов без тега",
             "; ".join(f"{t} -> {r.path} (правила Claude {', '.join(map(str, r.rules)) or 'не заданы'},ветка по умолчанию {r.default_branch or 'не задана'}, "
                       f"ветки бэкпорта {', '.join(r.backport_branches) or 'не заданы'})"
                       for t, r in repos.items()))
    log.info("Хосты TFS, на которые разрешены запросы: %s", ", ".join(tfs_hosts))
    log.info("Действия по столбцам доски: %s",
             "; ".join(f"{name}: {', '.join(c.actions) or '-'}{' (справка)' if c.use_help else ''}"
                       for name, c in cfg.columns.items()) or "не заданы (секция columns в конфиге)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
