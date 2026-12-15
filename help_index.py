"""Индекс справки по продукту для проверок bugDan: нарезка md-страниц справки на фрагменты, векторы фрагментов
(модель эмбеддингов) и поиск фрагментов, похожих на текст бага.

Работает в отдельном виртуальном окружении (sentence-transformers, torch, numpy - requirements-help.txt):
сервер bugDan запускает поиск подпроцессом (product_help.py) только для проверок со справкой, поэтому модель
занимает память лишь на время поиска.

    python help_index.py build <папка справки с md> <папка индекса> [--model deepvk/USER-bge-m3]
    python help_index.py search <папка индекса> [--top 5] [--threshold 0.6] < {"text": "<текст бага>"}
    python help_index.py search <папка индекса> --text "<текст>"  (проверка вручную)

build нарезает справку, считает векторы фрагментов и сохраняет индекс. На CPU это долго, поэтому векторы
сохраняются частями: прерванная сборка при повторном запуске продолжается с места остановки (если справка
и модель не менялись). Индекс готов, когда в его папке появился meta.json.

search читает из stdin JSON {"text": "..."} (или текст из --text) и пишет в stdout JSON
{"model": ..., "best_score": <лучшее сходство>, "fragments": [...]} - фрагменты со сходством не ниже порога,
лучшие первыми. Ошибки пишутся в stderr, код возврата при ошибке - 1."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

DEFAULT_MODEL = "deepvk/USER-bge-m3"
MAX_SEQ_LENGTH = 512  # Сколько токенов фрагмента или запроса учитывает модель: длиннее - заметно медленнее на CPU
CHUNK_CHARS = 1500  # Наибольший размер текста фрагмента; длинный раздел страницы делится по абзацам и строкам
MIN_CHUNK_CHARS = 40  # Разделы короче (только заголовок, картинка) в индекс не попадают
SKIP_FILES = {"hmcontent.md"}  # Оглавление справки: только ссылки на страницы
PART_SIZE = 512  # Сколько фрагментов в одной сохраненной части векторов при сборке
BATCH_SIZE = 16
DEFAULT_TOP = 5
DEFAULT_THRESHOLD = 0.6  # Фрагменты с косинусным сходством ниже не возвращаются
MAX_PER_FILE = 2  # Сколько фрагментов одной страницы справки возвращается не больше
MAX_QUERY_CHARS = 4000

META, CHUNKS, VECTORS, PARTS = "meta.json", "chunks.jsonl", "vectors.npy", "parts"

TITLE_RE = re.compile(r"^#\s+(.+)$")
SECTION_RE = re.compile(r"^>\s*\*\*Раздел:\*\*\s*(.+)$")
HELP_LINK_RE = re.compile(r"\*\*Справка:\*\*\s*\[[^\]]*\]\(([^)\s]+)\)")
AUDIENCE_RE = re.compile(r"^\*\*Целевая аудитория:\*\*")
HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*#*$")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
EMPHASIS_RE = re.compile(r"(\*\*|__)(.+?)\1")


def log(message: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {message}", file=sys.stderr, flush=True)


def clean(text: str) -> str:
    """Markdown -> простой текст: без картинок, ссылки - только их текст, без выделения жирным."""
    text = IMAGE_RE.sub("", text)
    text = LINK_RE.sub(r"\1", text)
    text = EMPHASIS_RE.sub(r"\2", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def split_long(body: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Делит текст на куски не длиннее limit: по абзацам, длинный абзац - по строкам, длинную строку - как есть."""
    pieces = []
    for paragraph in body.split("\n\n"):
        if len(paragraph) <= limit:
            pieces.append(paragraph)
            continue
        for line in paragraph.splitlines():
            pieces += [line[i:i + limit] for i in range(0, len(line), limit)] or [""]
    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + 2 + len(piece) > limit:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{piece}" if current else piece
    if current:
        chunks.append(current)
    return [c.strip() for c in chunks if c.strip()]


def page_chunks(path: Path) -> list[dict]:
    """Фрагменты страницы справки: по разделам (заголовки ##-####), длинный раздел делится на несколько.
    У фрагмента: file, title (заголовок страницы), section (путь в справке), heading (заголовок раздела),
    url (страница справки на сайте), text."""
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    title = section = url = ""
    body_lines = []
    for line in lines:
        if not title and (m := TITLE_RE.match(line)):
            title = m.group(1).strip()
        elif not section and (m := SECTION_RE.match(line)):
            section = clean(m.group(1))
        elif not url and AUDIENCE_RE.match(line):
            url = (m.group(1) if (m := HELP_LINK_RE.search(line)) else "")
        else:
            body_lines.append(line)
    title = clean(title) or path.stem
    sections, heading, current, path_headings = [], "", [], {}
    for line in body_lines:
        if m := HEADING_RE.match(line):
            sections.append((heading, current))
            level = len(m.group(1))
            path_headings = {k: v for k, v in path_headings.items() if k < level} | {level: clean(m.group(2))}
            heading, current = " > ".join(path_headings[k] for k in sorted(path_headings)), []
        else:
            current.append(line)
    sections.append((heading, current))
    chunks = []
    for heading, section_lines in sections:
        body = clean("\n".join(section_lines))
        if len(body) < MIN_CHUNK_CHARS:
            continue
        for text in split_long(body):
            chunks.append({"file": path.name, "title": title, "section": section, "heading": heading, "url": url,
                           "text": text})
    return chunks


def embedding_text(chunk: dict) -> str:
    """Текст фрагмента для модели: путь в справке, заголовки страницы и раздела, текст."""
    return "\n".join(p for p in (chunk["section"], chunk["title"], chunk["heading"], chunk["text"]) if p)


def collect_chunks(help_dir: Path) -> list[dict]:
    files = sorted(p for p in help_dir.glob("*.md") if p.name not in SKIP_FILES)
    if not files:
        raise SystemExit(f"В {help_dir} нет md-файлов справки")
    return [chunk for path in files for chunk in page_chunks(path)]


def load_model(name: str):
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(name, device="cpu")
    model.max_seq_length = MAX_SEQ_LENGTH
    return model


def build(help_dir: Path, index_dir: Path, model_name: str) -> None:
    import numpy as np
    started = time.monotonic()
    chunks = collect_chunks(help_dir)
    log(f"Фрагментов: {len(chunks)} из {help_dir}")
    index_dir.mkdir(parents=True, exist_ok=True)
    (index_dir / META).unlink(missing_ok=True)  # Пока сборка не закончена, индекс не считается готовым
    chunks_data = "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in chunks).encode("utf-8")
    # Части векторов от прошлой сборки годятся, только если фрагменты и модель те же
    stamp = hashlib.sha256(chunks_data + model_name.encode("utf-8")).hexdigest()
    parts_dir = index_dir / PARTS
    stamp_file = parts_dir / "stamp.txt"
    if not stamp_file.is_file() or stamp_file.read_text(encoding="utf-8") != stamp:
        if parts_dir.is_dir():
            for old in parts_dir.iterdir():
                old.unlink()
        parts_dir.mkdir(exist_ok=True)
        stamp_file.write_text(stamp, encoding="utf-8")
    (index_dir / CHUNKS).write_bytes(chunks_data)
    model = load_model(model_name)
    log(f"Модель {model_name} загружена")
    parts = range(0, len(chunks), PART_SIZE)
    for number, start in enumerate(parts):
        part_file = parts_dir / f"{number:05d}.npy"
        if part_file.is_file():
            continue
        texts = [embedding_text(c) for c in chunks[start:start + PART_SIZE]]
        part_started = time.monotonic()
        vectors = model.encode(texts, batch_size=BATCH_SIZE, normalize_embeddings=True, convert_to_numpy=True)
        np.save(part_file, vectors.astype(np.float32))
        done = min(start + PART_SIZE, len(chunks))
        log(f"Векторы: {done}/{len(chunks)} ({time.monotonic() - part_started:.0f} с на часть, "
            f"всего {(time.monotonic() - started) / 60:.0f} мин)")
    vectors = np.concatenate([np.load(parts_dir / f"{n:05d}.npy") for n in range(len(parts))])
    np.save(index_dir / VECTORS, vectors)
    meta = {"model": model_name, "dim": int(vectors.shape[1]), "count": len(chunks), "max_seq_length": MAX_SEQ_LENGTH,
            "source": str(help_dir.resolve()), "built": datetime.now().isoformat(timespec="seconds")}
    (index_dir / META).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    for part in parts_dir.iterdir():
        part.unlink()
    parts_dir.rmdir()
    log(f"Индекс готов: {index_dir} ({len(chunks)} фрагментов, {(time.monotonic() - started) / 60:.0f} мин)")


def search(index_dir: Path, query: str, top: int, threshold: float) -> dict:
    # Модель берется из кэша Hugging Face, скачанной при сборке индекса: без запросов в интернет при каждом поиске
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    import numpy as np
    meta_file = index_dir / META
    if not meta_file.is_file():
        raise SystemExit(f"Индекс справки не собран: нет {meta_file}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    query = query.strip()[:MAX_QUERY_CHARS]
    if not query:
        return {"model": meta["model"], "best_score": None, "fragments": []}
    started = time.monotonic()
    model = load_model(meta["model"])
    loaded = time.monotonic()
    vector = model.encode([query], normalize_embeddings=True, convert_to_numpy=True)[0].astype(np.float32)
    vectors = np.load(index_dir / VECTORS, mmap_mode="r")
    scores = vectors @ vector
    order = np.argsort(-scores)
    with (index_dir / CHUNKS).open(encoding="utf-8") as f:
        chunks = f.readlines()
    fragments, per_file = [], {}
    for i in order:
        score = float(scores[i])
        if score < threshold or len(fragments) >= top:
            break
        chunk = json.loads(chunks[i])
        if per_file.get(chunk["file"], 0) >= MAX_PER_FILE:
            continue
        per_file[chunk["file"]] = per_file.get(chunk["file"], 0) + 1
        fragments.append(chunk | {"score": round(score, 3)})
    log(f"Модель загружена за {loaded - started:.1f} с, поиск {time.monotonic() - loaded:.1f} с, "
        f"лучшее сходство {float(scores[order[0]]):.3f}, фрагментов не ниже порога {threshold}: {len(fragments)}")
    return {"model": meta["model"], "best_score": round(float(scores[order[0]]), 3), "fragments": fragments}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="command", required=True)
    b = commands.add_parser("build", help="собрать индекс справки")
    b.add_argument("help_dir", type=Path, help="папка с md-страницами справки")
    b.add_argument("index_dir", type=Path, help="папка индекса")
    b.add_argument("--model", default=DEFAULT_MODEL, help=f"модель эмбеддингов (по умолчанию {DEFAULT_MODEL})")
    s = commands.add_parser("search", help='найти фрагменты справки по тексту из stdin ({"text": "..."})')
    s.add_argument("index_dir", type=Path, help="папка индекса")
    s.add_argument("--text", help="текст для поиска вместо JSON из stdin (для проверки вручную)")
    s.add_argument("--top", type=int, default=DEFAULT_TOP, help=f"сколько фрагментов вернуть (по умолчанию {DEFAULT_TOP})")
    s.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                   help=f"наименьшее косинусное сходство (по умолчанию {DEFAULT_THRESHOLD})")
    args = p.parse_args()
    if args.command == "build":
        build(args.help_dir, args.index_dir, args.model)
        return
    # В stdout должен попасть только JSON с ответом, а библиотеки пишут туда свое, в том числе при выходе
    # (например, colorama из tqdm при PYCHARM_HOSTED дописывает сброс цвета "\x1b[0m"). Поэтому на время поиска
    # stdout процесса направлен в stderr, а ответ пишется в сохраненный дескриптор настоящего stdout.
    sys.stdout.flush()
    result_fd = os.dup(1)
    os.dup2(2, 1)
    try:
        query = args.text if args.text is not None else json.loads(sys.stdin.buffer.read().decode("utf-8"))["text"]
    except (ValueError, KeyError, TypeError) as e:
        raise SystemExit(f'В stdin нужен JSON {{"text": "..."}} в UTF-8: {e!r}')
    result = search(args.index_dir, query, args.top, args.threshold)
    with os.fdopen(result_fd, "wb") as out:
        out.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
