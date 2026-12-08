"""Бэкпорт исправления бага в ветки версий по тегу AIBackport или Backport (endpoint /check-work-item сервера).

Когда карточку бага с тегом AIBackport или Backport переносят в столбец с действием backport в секции "columns"
config.json (или ставят тег на карточку в таком столбце),
изменения связанного с ней pull request или коммита переносятся в каждую ветку из "backport_branches" репозитория
в config.json: создается ветка <ветка исправления>-<ветка версии>, в нее коммитятся изменения, и создается
pull request в ветку версии. После обработки теги AIBackport и Backport снимаются, чтобы их можно было поставить снова.

Если для репозитория заданы правила ("rule" в config.json), Claude по ним выбирает файлы, которые не нужно
переносить (например, changelog), а конфликты, оставшиеся после git apply --3way, разрешает с учетом этих правил."""
import html
import json
import logging
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

# Теги бэкпорта (BACKPORT_TAG - основной, указывается в комментариях) после обработки снимаются
from board_checker import (BACKPORT_TAG, BACKPORT_TAGS, COMMIT_LINK_RE, backport_tags, links_in_comments, mention,
                           pull_requests)
import bug_fixer
from bug_fixer import (COMMENTS_RULE, REPO_LOCK, ask_claude, branch_prefix, check_repo, git, pr_template,
                       remote_branches, usage_summary)
from tfs import (History, WorkItem, add_workitem_comment, create_pull_request, get_commit,
                 linked_commits, load_history, load_workitem, mention_html, repository_id, set_workitem_tag)

ERROR_LIMIT = 500  # Сколько символов текста ошибки по ветке попадает в комментарий карточки

NO_REPO_COMMENT = """{person}, бэкпорт не выполнен: на карточке нет тега репозитория ({tags}).<br>
Поставьте тег репозитория и снова поставьте тег {tag}."""

NO_BRANCHES_COMMENT = """{person}, бэкпорт не выполнен: в config.json сервера для репозитория {repos} не заданы ветки \
для бэкпорта (backport_branches)."""

NO_SOURCE_COMMENT = """{person}, бэкпорт не выполнен: в карточке нет связанного pull request (не отмененного) или коммита \
- ни в разделе Development, ни ссылкой в комментариях.<br>
Привяжите pull request или коммит с исправлением и снова поставьте тег {tag}."""

MANY_SOURCES_COMMENT = """{person}, бэкпорт не выполнен: в карточке бага для бэкпорта должен быть привязан 1 элемент \
разработки - pull request или (если pull request нет) коммит, а найдено несколько:<br>
{links}<br>
Оставьте один элемент разработки и снова поставьте тег {tag}."""

OTHER_REPO_COMMENT = """{person}, бэкпорт не выполнен: {kind} <a href="{url}">{url}</a> из репозитория, для которого \
в config.json сервера не заданы ветки бэкпорта (теги репозиториев карточки: {repos})."""

ERROR_COMMENT = """{person}, бэкпорт не выполнен из-за ошибки:<br>{error}"""

RESULT_COMMENT = """{person}, {result} для бэкпорта изменений из {kind} <a href="{url}">{url}</a>:<br>
{created}{failed}{skipped}"""

SKIP_PROMPT = """Изменения исправления бага переносятся (бэкпорт) из основной ветки в ветки выпущенных версий.
Правила репозитория (в них могут быть правила бэкпорта):
---
{rules}
---
Измененные файлы:
{files}

Какие из этих файлов по правилам НЕ нужно переносить в ветки версий? Ответь только JSON-массивом путей
из списка выше, без пояснений, например ["a/CHANGELOG.md"]. Если переносить нужно все файлы, ответь [].
"""

CONFLICT_PROMPT = """Ты работаешь в репозитории {repo}, в рабочей папке ветки версии {target}.
В нее переносятся (бэкпорт) изменения исправления бага из {kind} {url} ("{title}").
Изменения применены через git apply --3way, но в файлах остались конфликты (маркеры <<<<<<< ======= >>>>>>>):
{files}
{rules}Задача:
1. Разреши конфликты в этих файлах: перенеси суть исправления в код ветки {target}, сохранив то, что есть
   только в этой ветке. Если для ветки {target} что-то из изменений не подходит, адаптируй его под ее код.
   {comments}
2. Других файлов не меняй, вспомогательных файлов не создавай, коммитов не делай.
3. В ответе кратко опиши, как разрешены конфликты. Текст попадет в описание pull request, поэтому пиши
   без markdown-заголовков.
"""

RULES_PROMPT = """Правила репозитория, которые нужно соблюдать:
---
{rules}
---
"""

CONFLICT_MARKER_RE = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)

log = logging.getLogger("bugdan")

# Бэкпорт обращается к TFS и git, поэтому идет в фоне по одному, а сервер сразу отвечает TFS.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backport")
_pending: set[int] = set()  # Карточки, бэкпорт которых ждет запуска или идет: повтор события пропускается
_pending_lock = threading.Lock()


@dataclass
class Source:
    """Элемент разработки карточки, изменения которого переносятся в ветки версий."""
    kind: str  # "pull request" или "коммит"
    url: str  # Ссылка в веб-интерфейсе
    title: str
    repo_id: str
    author: dict | None
    branch: str  # Ветка исправления, к имени которой добавляется ветка версии
    diff: list[str]  # Аргументы git diff, которые дают изменения элемента
    commits: list[str]  # Коммиты, которые нужны для git diff
    refs: list[str]  # Ветки, в которых эти коммиты стоит искать на сервере


class BackportError(Exception):
    """Бэкпорт в ветку версии не выполнен; текст - для комментария карточки."""


def submit(bug_id: int, url: str, column: str, repos: dict) -> bool:
    """Ставит бэкпорт карточки, перенесенной в столбец column, в очередь. repos - репозитории по тегам
    (server.Repo: path, backport_branches). False, если бэкпорт этой карточки уже ждет запуска или идет (повтор события)."""
    with _pending_lock:
        if bug_id in _pending:
            return False
        _pending.add(bug_id)
    _executor.submit(_run, bug_id, url, column, repos)
    return True


def _run(bug_id: int, url: str, column: str, repos: dict) -> None:
    """Загружает карточку и выполняет бэкпорт, если она еще в столбце column и на ней стоит тег. После обработки
    (успешной или нет) снимает тег; при неожиданной ошибке добавляет в карточку комментарий."""
    try:
        item = load_workitem(url, with_comments=False)
        if item.board_column.strip().lower() != column.strip().lower():
            log.info("Карточка %s: бэкпорт пропущен, карточка уже в столбце %s", bug_id, item.board_column or "-")
            return
        if not backport_tags(item.tags):
            log.info("Карточка %s: бэкпорт пропущен, теги %s уже сняты", bug_id, ", ".join(BACKPORT_TAGS))
            return
        history = load_history(item)
        try:
            backport(item, url, history, column, repos)
        except Exception as e:
            log.exception("Карточка %s: ошибка бэкпорта", bug_id)
            _comment(url, ERROR_COMMENT.format(person=_person(url, history, column), error=_error_html(e)))
        _remove_tags(bug_id, url, backport_tags(item.tags))
    except Exception:
        log.exception("Карточка %s: ошибка бэкпорта", bug_id)
    finally:
        with _pending_lock:
            _pending.discard(bug_id)


def backport(item: WorkItem, url: str, history: History, column: str, repos: dict) -> None:
    """Бэкпорт изменений элемента разработки карточки в ветки версий ее репозитория. Если ветки бэкпорта
    не заданы или элемент разработки не найден (или их несколько), в карточку добавляется комментарий об этом."""
    person = _person(url, history, column)
    card_tags = {t.lower() for t in item.tags}
    card_repos = {tag: repo for tag, repo in repos.items() if tag in card_tags}
    if not card_repos:
        _comment(url, NO_REPO_COMMENT.format(person=person, tags=html.escape(", ".join(sorted(repos))),
                                             tag=BACKPORT_TAG))
        log.warning("Карточка %s: бэкпорт не выполнен, на карточке нет тега репозитория", item.id)
        return
    targets = {tag: repo for tag, repo in card_repos.items() if repo.backport_branches}
    if not targets:
        _comment(url, NO_BRANCHES_COMMENT.format(person=person, repos=html.escape(", ".join(sorted(card_repos)))))
        log.warning("Карточка %s: бэкпорт не выполнен, для репозиториев %s не заданы backport_branches", item.id,
                    ", ".join(sorted(card_repos)))
        return

    prs = [pr for pr in pull_requests(item, history) if pr.status != "abandoned"]
    commits = [] if prs else _commits(item, history)
    sources = prs or commits
    if not sources:
        _comment(url, NO_SOURCE_COMMENT.format(person=person, tag=BACKPORT_TAG))
        log.warning("Карточка %s: бэкпорт не выполнен, нет связанного pull request или коммита", item.id)
        return
    if len(sources) > 1:
        links = "<br>".join(f'- <a href="{html.escape(s.url)}">{html.escape(s.url)}</a>' for s in sources)
        _comment(url, MANY_SOURCES_COMMENT.format(person=person, links=links, tag=BACKPORT_TAG))
        log.warning("Карточка %s: бэкпорт не выполнен, элементов разработки несколько: %s", item.id,
                    ", ".join(s.url for s in sources))
        return
    source = _pr_source(prs[0]) if prs else _commit_source(commits[0], url, item)

    with REPO_LOCK:
        found = _find_repo(targets, source.repo_id)
        if found is None:
            _comment(url, OTHER_REPO_COMMENT.format(person=person, kind=source.kind, url=html.escape(source.url),
                                                    repos=html.escape(", ".join(sorted(card_repos)))))
            log.warning("Карточка %s: бэкпорт не выполнен, %s %s не из репозиториев %s", item.id, source.kind,
                        source.url, ", ".join(sorted(targets)))
            return
        repo, repo_url, remote = found
        _ensure_commits(repo.path, remote, source)
        skipped = _skipped_files(repo.path, source, repo.rule_text, item.id)
        created, failed = [], []
        for target in repo.backport_branches:
            try:
                pr_url = backport_branch(repo.path, repo_url, remote, source, target, item, url, skipped,
                                         repo.rule_text)
                created.append((target, pr_url))
                log.info("Карточка %s: бэкпорт в %s - %s", item.id, target, pr_url)
            except Exception as e:
                failed.append((target, e))
                log.error("Карточка %s: бэкпорт в %s не выполнен: %s", item.id, target, e)

    author = mention_html(url, source.author) if source.author else person
    _comment(url, RESULT_COMMENT.format(
        person=author, result="созданы pull request" if created else "не удалось создать pull request",
        kind=source.kind, url=html.escape(source.url),
        created="".join(f'- {html.escape(t)}: <a href="{html.escape(u)}">{html.escape(u)}</a><br>'
                        for t, u in created),
        # Заголовок списка ошибок нужен, только когда часть веток прошла успешно (иначе это уже сказано в начале)
        failed=("Не удалось создать pull request:<br>" if created and failed else "")
        + "".join(f"- {html.escape(t)}: {_error_html(e)}<br>" for t, e in failed),
        skipped=("По правилам бэкпорта не переносились: " + html.escape(", ".join(skipped)) + "<br>"
                 if skipped else "")))


def backport_branch(repo_path: Path, repo_url: str, remote: str, source: Source, target: str,
                    item: WorkItem, url: str, skipped: list[str] = (), rules: str | None = None) -> str:
    """Создает от ветки версии target ветку <ветка исправления>-<target> с изменениями source (без файлов skipped)
    и pull request из нее в target; возвращает ссылку на pull request. Конфликты git apply разрешает Claude
    с учетом правил rules. Ошибки - в BackportError или RuntimeError (git, TFS)."""
    heads = remote_branches(repo_path, remote)
    if target not in heads:
        raise BackportError(f"ветки {target} нет в репозитории")
    branch = f"{source.branch}-{target}"
    if branch in heads:
        raise BackportError(f"ветка {branch} уже есть на сервере - бэкпорт в нее уже выполнялся")
    _ensure_commits(repo_path, remote, source)
    git("fetch", remote, f"refs/heads/{target}", cwd=repo_path)
    base_sha = git("rev-parse", "FETCH_HEAD", cwd=repo_path)

    folder = f"{item.id}-backport-" + re.sub(r"[^\w.-]+", "-", target)
    worktree = repo_path.parent / f"{repo_path.name}-ai" / folder
    patch = worktree.parent / f"{folder}.patch"
    if worktree.exists():
        raise BackportError(f"папка {worktree} уже существует, удалите ее")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    git("diff", "--binary", f"--output={patch}", *source.diff, "--", *_exclude_pathspecs(skipped), cwd=repo_path)
    if not patch.stat().st_size:
        patch.unlink()
        raise BackportError(f"в {source.kind} нет изменений файлов")

    git("worktree", "add", "--detach", str(worktree), base_sha, cwd=repo_path)
    resolution = ""
    try:
        try:
            git("apply", "--3way", str(patch), cwd=worktree)
        except RuntimeError as e:
            conflicts = git("diff", "--name-only", "--diff-filter=U", cwd=worktree).splitlines()
            if not conflicts:
                raise BackportError(f"изменения не применились - {e}")
            resolution = _resolve_conflicts(worktree, repo_url, source, target, conflicts, rules, item.id)
            git("add", "-A", cwd=worktree)
        if not git("diff", "--cached", "--name-only", cwd=worktree):
            raise BackportError("изменения уже есть в ветке")
        git("switch", "-c", branch, cwd=worktree)
        git("commit", "-F", "-", cwd=worktree,
            input=f"#{item.id} {item.title}\n\nБэкпорт в {target}: {source.url}\n")
        git("push", remote, f"refs/heads/{branch}:refs/heads/{branch}", cwd=worktree)
    finally:
        git("worktree", "remove", "--force", str(worktree), cwd=repo_path)
        patch.unlink(missing_ok=True)
        try:
            git("branch", "-D", branch, cwd=repo_path)  # Ветка нужна только на сервере
        except RuntimeError:
            pass

    description = f"Карточка: {url}\n\nБэкпорт в ветку {target} изменений из {source.kind} {source.url}."
    if skipped:
        description += "\n\nПо правилам бэкпорта не переносились: " + ", ".join(skipped)
    if resolution:
        description += f"\n\nКонфликты разрешены Claude:\n{resolution}"
    try:
        template = pr_template(repo_path, base_sha, target)
    except RuntimeError as e:
        log.warning("Карточка %s: не удалось прочитать шаблон описания pull request: %s", item.id, e)
        template = ""
    return create_pull_request(repo_url, branch, target, f"[{target}] {source.title}", description, template=template)


def _exclude_pathspecs(paths) -> list[str]:
    return [f":(exclude,literal){p}" for p in paths]


def _skipped_files(repo: Path, source: Source, rules: str | None, bug_id: int) -> list[str]:
    """Файлы изменений source, которые по правилам репозитория не нужно переносить (их выбирает Claude).
    Без правил - пусто. Если Claude не ответил, бэкпорт не выполняется (BackportError)."""
    files = git("diff", "--name-only", *source.diff, cwd=repo).splitlines()
    if not rules or not files:
        return []
    prompt = SKIP_PROMPT.format(rules=rules, files="\n".join(files))
    try:
        res = ask_claude(repo, prompt, bug_fixer.SLUG_MODEL, tools="", max_turns=1)
        log.info("Карточка %s: выбор файлов для бэкпорта: %s", bug_id, usage_summary(res))
        match = re.search(r"\[.*\]", res["result"], re.DOTALL)
        chosen = json.loads(match.group(0)) if match else None
    except SystemExit as e:
        raise BackportError(f"Claude не выбрал файлы для бэкпорта по правилам: {e.code}") from None
    except ValueError as e:
        raise BackportError(f"Claude вернул некорректный список файлов: {e}") from None
    if not isinstance(chosen, list):
        raise BackportError(f"Claude не вернул список файлов, которые не нужно переносить: {res['result'][:200]!r}")
    skipped = [f for f in files if f in {str(c).strip() for c in chosen}]
    if skipped:
        log.info("Карточка %s: по правилам не переносятся: %s", bug_id, ", ".join(skipped))
    if len(skipped) == len(files):
        raise BackportError("по правилам бэкпорта переносить нечего: исключены все файлы " + ", ".join(files))
    return skipped


def _resolve_conflicts(worktree: Path, repo_url: str, source: Source, target: str, conflicts: list[str],
                       rules: str | None, bug_id: int) -> str:
    """Разрешает конфликты git apply в worktree через Claude; возвращает его описание разрешения."""
    log.info("Карточка %s: конфликты в %s, разрешает Claude: %s", bug_id, target, ", ".join(conflicts))
    prompt = CONFLICT_PROMPT.format(repo=repo_url, target=target, kind=source.kind, url=source.url,
                                    title=source.title, files="\n".join(f"- {f}" for f in conflicts),
                                    rules=RULES_PROMPT.format(rules=rules) if rules else "",
                                    comments=COMMENTS_RULE)
    try:
        res = ask_claude(worktree, prompt, bug_fixer.MODEL, allow_edits=True)
    except SystemExit as e:
        raise BackportError("конфликты в файлах " + ", ".join(conflicts) + f" не разрешены: {e.code}") from None
    log.info("Карточка %s: разрешение конфликтов в %s: %s", bug_id, target, usage_summary(res))
    left = [f for f in conflicts if (worktree / f).is_file()
            and CONFLICT_MARKER_RE.search((worktree / f).read_text(encoding="utf-8", errors="replace"))]
    if left:
        raise BackportError("после Claude в файлах остались маркеры конфликтов: " + ", ".join(left))
    return res["result"].strip()


def _commits(item: WorkItem, history: History) -> list:
    """Коммиты карточки: связанные в секции Development и по ссылкам из комментариев, без повторов.
    Коммит по ссылке из комментария, который не удалось получить, пропускается с предупреждением в логе."""
    found = {}
    for link in linked_commits(item.relations):
        commit = get_commit(link, item.collection)
        found.setdefault(commit.sha.lower(), commit)
    for link in links_in_comments(history.comments, COMMIT_LINK_RE):
        sha = link.rstrip("/").rsplit("/", 1)[-1].lower()
        if any(s.startswith(sha) for s in found):
            continue
        try:
            commit = get_commit(link, item.collection)
        except (RuntimeError, ValueError, requests.RequestException) as e:
            log.warning("Карточка %s: коммит из комментария пропущен: %s", item.id, e)
            continue
        found.setdefault(commit.sha.lower(), commit)
    return list(found.values())


def _pr_source(pr) -> Source:
    """Изменения pull request: для завершенного - что слияние добавило в целевую ветку, для остальных -
    изменения ветки pull request относительно общего предка с целевой веткой."""
    if not (pr.merge_target_commit and (pr.merge_commit if pr.status == "completed" else pr.merge_source_commit)):
        raise RuntimeError(f"TFS не вернул коммиты слияния pull request {pr.url}")
    if pr.status == "completed":
        diff, commits = [pr.merge_target_commit, pr.merge_commit], [pr.merge_target_commit, pr.merge_commit]
    else:
        diff = [f"{pr.merge_target_commit}...{pr.merge_source_commit}"]
        commits = [pr.merge_target_commit, pr.merge_source_commit]
    return Source("pull request", pr.url, pr.title, pr.repo_id, pr.created_by, pr.source_branch, diff, commits,
                  [pr.target_branch, pr.source_branch])


def _commit_source(commit, url: str, item: WorkItem) -> Source:
    """Изменения коммита относительно его первого родителя. Ветки исправления у коммита нет, поэтому ветки бэкпорта
    называются <префикс команды>/<номер карточки>-backport-<ветка версии>."""
    title = commit.message.strip().splitlines()[0] if commit.message.strip() else f"#{item.id} {item.title}"
    return Source("коммит", commit.url, title, commit.repo_id, commit.author,
                  f"{branch_prefix(url, item.area, '')}/{item.id}-backport", [f"{commit.sha}^", commit.sha],
                  [commit.sha], [])


def _find_repo(targets: dict, repo_id: str):
    """(репозиторий из targets с id repo_id, его url, remote) или None, если такого нет."""
    for tag, repo in targets.items():
        try:
            repo_url, _, remote = check_repo(repo.path)
            if repository_id(repo_url).lower() == repo_id.lower():
                return repo, repo_url, remote
        except (SystemExit, RuntimeError, ValueError, requests.RequestException) as e:
            log.warning("Репозиторий %s (%s) пропущен: %s", tag, repo.path, getattr(e, "code", e))
    return None


def _has_commit(repo: Path, sha: str) -> bool:
    try:
        git("cat-file", "-e", f"{sha}^{{commit}}", cwd=repo)
        return True
    except RuntimeError:
        return False


def _ensure_commits(repo: Path, remote: str, source: Source) -> None:
    """Получает с сервера коммиты, нужные для изменений source: из веток source.refs, иначе по sha."""
    missing = lambda: [c for c in source.commits if not _has_commit(repo, c)]
    for fetch in ([f"refs/heads/{r}" for r in source.refs if r], [*source.commits]):
        if not missing():
            return
        for ref in fetch:
            try:
                git("fetch", remote, ref, cwd=repo)
            except RuntimeError as e:
                log.debug("git fetch %s %s: %s", remote, ref, e)
    if left := missing():
        raise BackportError("не удалось получить с сервера коммиты " + ", ".join(c[:10] for c in left))


def _person(url: str, history: History, column: str) -> str:
    """Упоминание того, кто перенес карточку в столбец column (если его нет - последнего ответственного)."""
    return mention(url, history.moved_by(column) or history.last_assigned_to)


def _error_html(e: Exception) -> str:
    text = str(e) if isinstance(e, BackportError) else f"{type(e).__name__}: {e}"
    if len(text) > ERROR_LIMIT:
        text = text[:ERROR_LIMIT].rstrip() + " [...обрезано]"
    return html.escape(text)


def _comment(url: str, text: str) -> None:
    try:
        add_workitem_comment(url, text)
    except Exception as e:
        log.error("Не удалось добавить комментарий в карточку %s: %s", url, e)


def _remove_tags(bug_id: int, url: str, tags: list[str]) -> None:
    """Снимает теги бэкпорта, чтобы бэкпорт можно было запустить снова. Ошибка только пишется в лог."""
    for tag in tags:
        try:
            if set_workitem_tag(url, tag, present=False):
                log.info("Карточка %s: тег %s снят", bug_id, tag)
        except Exception as e:
            log.warning("Карточка %s: не удалось снять тег %s: %s", bug_id, tag, e)
