import os
import shutil
import json
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, request, Response, send_file, jsonify
from werkzeug.utils import safe_join

# Корневая папка хранилища – из переменной окружения или ./storage
STORAGE_ROOT = Path(os.environ.get("STORAGE_ROOT", "./storage")).resolve()
# Создаём папку, если её ещё нет
STORAGE_ROOT.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)


def resolve_path(url_path: str) -> Path: # Проверяем, что запрошенный путь не выходит за пределы STORAGE_ROOT
    try:
        # safe_join защищает от path traversal
        resolved = Path(safe_join(str(STORAGE_ROOT), url_path.lstrip("/")))
    except Exception:
        return None
    # Убеждаемся, что итоговый путь внутри хранилища
    try:
        resolved.resolve().relative_to(STORAGE_ROOT.resolve())
    except ValueError:
        return None
    return resolved


def format_mtime(path: Path) -> str:
    mtime = path.stat().st_mtime
    dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


def error(message: str, status: int) -> Response: # Возврат JSON-ошибок
    return Response(
        json.dumps({"error": message}, ensure_ascii=False),
        status=status,
        mimetype="application/json",
    )


# Маршруты: корень и любой вложенный путь
@app.route("/", defaults={"url_path": ""}, methods=["GET", "PUT", "HEAD", "DELETE"])
@app.route("/<path:url_path>",            methods=["GET", "PUT", "HEAD", "DELETE"])
def storage(url_path: str):
    # Проверяем путь
    fs_path = resolve_path(url_path)
    if fs_path is None:
        return error("Недопустимый путь", 400)

    method = request.method

    # Обработка PUT – создание/обновление файла (или копирование)
    if method == "PUT":
        return handle_put(fs_path)

    # DELETE – удаление файла или папки
    if method == "DELETE":
        return handle_delete(fs_path)

    # GET и HEAD отдают либо содержимое файла, либо список папки
    if method in ("GET", "HEAD"):
        if fs_path.is_dir():
            return handle_list_dir(fs_path, head_only=(method == "HEAD"))
        if fs_path.is_file():
            return handle_get_file(fs_path, head_only=(method == "HEAD"))
        return error("Файл или каталог не найден", 404)

    # Если метод не разрешён
    return error("Метод не поддерживается", 405)


def handle_put(fs_path: Path) -> Response: # PUT-запрос: либо копирование через заголовок X-Copy-From, либо загрузка тела
    copy_from = request.headers.get("X-Copy-From")

    if copy_from:
        # Проверяем исходный путь
        src_path = resolve_path(copy_from)
        if src_path is None:
            return error("Недопустимый путь источника", 400)
        if not src_path.is_file():
            return error(f"Источник не найден: {copy_from}", 404)

        # Создаём родительские папки, если нужно
        fs_path.parent.mkdir(parents=True, exist_ok=True)
        existed = fs_path.exists()
        shutil.copy2(src_path, fs_path)  # copy2 сохраняет метаданные

        # 200 – если файл был и перезаписали, 201 – если создали новый
        status = 200 if existed else 201
        return Response(
            json.dumps({"message": "Файл скопирован", "path": "/" + str(fs_path.relative_to(STORAGE_ROOT)).replace("\\", "/")}, ensure_ascii=False),
            status=status,
            mimetype="application/json",
        )

    # Обычная загрузка файла
    # Проверяем, не пустое ли тело (content_length == 0 или stream пустой)
    if not request.content_length and not request.data and request.stream.read(1) == b"":
        return error("Тело запроса пустое", 400)

    # Создаём родительские папки
    fs_path.parent.mkdir(parents=True, exist_ok=True)
    existed = fs_path.exists()

    # Пишем по кускам
    chunk_size = 64 * 1024  # 64 КБ
    with open(fs_path, "wb") as f:
        stream = request.stream
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            f.write(chunk)

    status = 200 if existed else 201
    return Response(
        json.dumps({
            "message": "Файл сохранён",
            "path": "/" + str(fs_path.relative_to(STORAGE_ROOT)).replace("\\", "/"),
            "size": fs_path.stat().st_size,
        }, ensure_ascii=False),
        status=status,
        mimetype="application/json",
    )


def handle_get_file(fs_path: Path, head_only: bool) -> Response: # Отдаём файл клиенту (GET) или только заголовки (HEAD)
    stat = fs_path.stat()
    # Собираем полезные заголовки
    headers = {
        "Content-Length": str(stat.st_size),
        "Last-Modified":  format_mtime(fs_path),
    }

    if head_only:
        # HEAD – только заголовки, без тела
        return Response(status=200, headers=headers)

    response = send_file(
        fs_path,
        as_attachment=False,
        download_name=fs_path.name,
    )
    response.headers.remove("Date")  # убираем Date от send_file, сервер добавит свой
    return response


def handle_list_dir(fs_path: Path, head_only: bool) -> Response:
    entries = []
    for item in sorted(fs_path.iterdir()):  # сортировка
        stat = item.stat()
        rel  = "/" + str(item.relative_to(STORAGE_ROOT)).replace("\\", "/")
        entry = {
            "name":          item.name,
            "path":          rel,
            "type":          "directory" if item.is_dir() else "file",
            "size":          stat.st_size if item.is_file() else None,
            "last_modified": format_mtime(item),
        }
        entries.append(entry)

    # Формируем тело ответа
    body = json.dumps({"path": "/" + str(fs_path.relative_to(STORAGE_ROOT)), "entries": entries}, ensure_ascii=False, indent=2)
    headers = {"Content-Length": str(len(body.encode())), "Content-Type": "application/json"}

    if head_only:
        return Response(status=200, headers=headers)

    return Response(body, status=200, mimetype="application/json")


def handle_delete(fs_path: Path) -> Response: # Удаление файла или папки рекурсивно
    if not fs_path.exists():
        return error("Файл или каталог не найден", 404)

    if fs_path.is_file():
        fs_path.unlink()  # просто удаляем файл
        return Response(
            json.dumps({"message": "Файл удалён"}),
            status=200,
            mimetype="application/json",
        )

    if fs_path.is_dir():
        shutil.rmtree(fs_path)  # удаляем всё дерево папки
        return Response(
            json.dumps({"message": "Каталог удалён рекурсивно"}),
            status=200,
            mimetype="application/json",
        )

    return error("Неизвестный тип объекта", 500)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"Storage root : {STORAGE_ROOT}")
    print(f"Listening on : http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)