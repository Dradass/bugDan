"""Справка по продукту для проверок bugDan: фрагменты справки, похожие на текст бага.

Поиск идет в отдельном процессе - help_index.py search в своем виртуальном окружении (HELP_PYTHON) по индексу
HELP_INDEX, собранному help_index.py build. Модель эмбеддингов загружается только на время поиска, а сервер
bugDan не зависит от torch и не держит модель в памяти. Если поиск не удался, проверка идет без справки."""
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from bug_fixer import CLAUDE_HIDDEN_ENV

HERE = Path(__file__).resolve().parent
# Python виртуального окружения поиска (requirements-help.txt); BUGDAN_HELP_PYTHON - другой путь
HELP_PYTHON = Path(os.environ.get("BUGDAN_HELP_PYTHON") or HERE / ".venv-help" / "Scripts" / "python.exe")
HELP_SCRIPT = HERE / "help_index.py"
HELP_INDEX = HERE / "webhelp" / "27.1" / "index"  # Папка индекса справки (help_index.py build)
HELP_TIMEOUT = 300  # Сколько секунд ждать поиска (вместе с загрузкой модели), потом процесс останавливается
HELP_TOP = 5  # Сколько фрагментов справки передается Claude не больше
HELP_THRESHOLD = 0.6  # Наименьшее косинусное сходство фрагмента с текстом бага; подбирается на реальных карточках
MAX_QUERY = 2000  # Сколько первых символов названия и описания бага используется для поиска

log = logging.getLogger("bugdan")


@dataclass
class Fragment:
    """Фрагмент справки, найденный по тексту бага."""
    file: str  # md-файл страницы справки
    title: str  # Заголовок страницы
    section: str  # Путь страницы в справке: "Администрирование > Безопасность > ..."
    heading: str  # Заголовок раздела страницы; пусто - начало страницы
    url: str  # Страница справки на сайте
    score: float  # Косинусное сходство с текстом бага
    text: str

    def __str__(self) -> str:
        return f"{self.file}{' § ' + self.heading if self.heading else ''} ({self.score:.2f})"


class HelpError(Exception):
    """Поиск по справке не удался."""


def search_help(query: str) -> tuple[list[Fragment], float | None]:
    """(фрагменты справки со сходством с query не ниже HELP_THRESHOLD, лучшие первыми, не больше HELP_TOP;
    лучшее сходство среди всех фрагментов). Ошибка запуска или поиска - HelpError."""
    if not HELP_PYTHON.is_file():
        raise HelpError(f"не найден Python окружения справки {HELP_PYTHON} (см. README, «Справка по продукту»)")
    args = [str(HELP_PYTHON), str(HELP_SCRIPT), "search", str(HELP_INDEX),
            "--top", str(HELP_TOP), "--threshold", str(HELP_THRESHOLD)]
    env = {k: v for k, v in os.environ.items() if k.upper() not in CLAUDE_HIDDEN_ENV}  # Без секретов сервера
    env["PYTHONIOENCODING"] = "utf-8"  # Сообщения об ошибках поиска - в UTF-8, а не в кодировке консоли
    try:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=HERE, env=env)
    except OSError as e:
        raise HelpError(f"не удалось запустить поиск по справке: {e}") from None
    try:
        stdout, stderr = proc.communicate(json.dumps({"text": query}, ensure_ascii=False).encode("utf-8"),
                                          timeout=HELP_TIMEOUT)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":  # python.exe виртуального окружения запускает интерпретатор дочерним процессом
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        proc.kill()
        proc.wait()
        raise HelpError(f"поиск по справке не завершился за {HELP_TIMEOUT} с, процесс остановлен") from None
    details = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise HelpError(f"поиск по справке завершился с кодом {proc.returncode}: {details[-1000:] or 'без описания'}")
    try:
        result = json.loads(stdout.decode("utf-8"))
        fragments = [Fragment(**{k: f[k] for k in Fragment.__dataclass_fields__}) for f in result["fragments"]]
        best = result.get("best_score")
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise HelpError(f"поиск по справке вернул некорректный ответ: {e!r}, "
                        f"конец ответа: {stdout[-200:].decode('utf-8', errors='replace')!r}") from None
    if details:
        log.debug("Поиск по справке: %s", details.splitlines()[-1])
    return fragments, best


def find_help(item_id: int, title: str, text: str) -> list[Fragment]:
    """Фрагменты справки для бага item_id по его названию и началу описания. Ошибка поиска пишется в лог,
    тогда результат пустой - проверка идет без справки."""
    try:
        fragments, best = search_help(f"{title}\n{text}"[:MAX_QUERY])
    except HelpError as e:
        log.warning("Карточка %s: справка не использована: %s", item_id, e)
        return []
    log.info("Карточка %s: справка: %s", item_id, ", ".join(map(str, fragments))
             or f"фрагментов со сходством от {HELP_THRESHOLD} нет (лучшее сходство {best})")
    return fragments
