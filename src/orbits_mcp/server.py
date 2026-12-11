"""Servidor MCP de Orbits: tools sobre la API REST."""

import asyncio
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations

from .client import (
    ApiError, OrbitsClient, build_bundle, course_bundles, jwt_claims, poll_device_login, raise_for_api, start_device_login,
)
from .remote import DOWNLOAD_TTL

READ_ONLY = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
IMPORT_TIMEOUT = 120.0
POLL_SECONDS = 1.0

mcp = FastMCP(
    "orbits",
    instructions="""Orbits es una plataforma de evaluaciones.
Sesión: si una tool responde que no hay sesión de Orbits, llama la tool login y muestra al usuario el enlace
(verificationUriComplete) y el código (userCode); cuando autorice en el navegador, vuelve a llamar login para confirmar.
Flujo para crear tests:
1. Antes de redactar un test lee el recurso orbits://docs/import-format (formato de test.json).
2. Usa list_courses y course_topics para obtener el course_id y reutilizar los nombres de temas existentes.
3. import_test crea el test como BORRADOR (no visible para alumnos). append_questions agrega preguntas a un test existente.
   update_question corrige enunciado, solución, dificultad, formato, config o alternativas de una pregunta
   (parte de lo actual en get_test). set_question_image reemplaza su imagen (mismo id, clave y orden).
   También: create_test/update_test/delete_test, reorder_questions, create_question/delete_question,
   regrade_question (recorregir tras cambiar la clave), contextos (create_context, update_context, set_context_image),
   temas (create_topic, delete_topic) y documentos (upload_document, document_download_link).
4. Si el resultado trae ok=false con problems [{path, message}], corrige exactamente esos puntos y reintenta.
5. set_test_published hace visible el test a los alumnos: úsalo SOLO si el usuario lo pide explícitamente.
Corrección de preguntas extensas: pending_grading y grade_answer (un nivel por criterio de la pauta).
Análisis: test_results, course_results, student_results, tag_summary, list_attempts, list_students, course_students,
monitor_tags y monitor_students. Todos los ids son enteros.
Respaldo: export_course descarga todos los tests de un curso como .zip reimportables (en remoto devuelve un enlace
de descarga: descárgalo tú mismo en la carpeta pedida).
Administración (solo rol ADMIN): usuarios (find_users, get_user, create_users, update_user, set_user_password),
inscripción por tags (list_tags, get_tag, create_tag, add_students_to_tag, remove_students_from_tag,
link_tag_to_course, unlink_tag_from_course, delete_tag), cursos (course_access, create_course, update_course,
delete_course), roles docentes y de monitor, instituciones, configuración de correo y Edubank, y edubits retroactivos.
Un alumno ve un curso si comparte una tag con él.
Si una tool responde status=confirmation_required, NO repitas la llamada por tu cuenta: muestra el summary al
usuario, espera su confirmación explícita y solo entonces repite la llamada con confirm_token.""",
)

_api: OrbitsClient | None = None


def _remote_pat() -> str | None:
    """PAT del usuario cuando el servidor corre en modo remoto (OAuth); None en stdio."""
    token = get_access_token()
    return token.token if token else None


def api() -> OrbitsClient:
    global _api
    if pat := _remote_pat():
        return mcp.auth.client_for(pat)
    if _api is None or not _api.pat:  # sin token: releer por si el usuario ya hizo login
        _api = OrbitsClient()
    return _api


def _local_files_allowed() -> None:
    # En remoto, una ruta "local" sería del servidor: leer o escribir ahí expondría su disco.
    if _remote_pat():
        raise ToolError(
            "El servidor remoto no accede a archivos locales (image_paths, save_zip_to, save_dir): "
            "envía las imágenes en `images` (base64); para bajar los .zip con imágenes usa export_course."
        )


_login_task: asyncio.Task | None = None
_login_flow: dict = {}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
async def login() -> dict:
    """Inicia sesión en Orbits desde el navegador. Si ya hay sesión devuelve el usuario (status ok).

    Si no, devuelve status pending con un enlace y un código que debes mostrar al usuario; cuando
    autorice, vuelve a llamar login para confirmar. Llamarla mientras está pendiente no inicia otro flujo.
    """
    global _login_task, _login_flow
    if _login_task and _login_task.done():
        task, _login_task = _login_task, None
        if not task.cancelled() and task.exception():
            return {"status": "error", "message": f"{task.exception()} Llama login de nuevo para obtener otro código."}
    if _login_task is None:
        try:
            return {"status": "ok", **await whoami()}
        except ApiError as e:
            if e.status not in (0, 401):  # solo falta de sesión o token inválido inician el flujo
                raise
        _login_flow = await start_device_login(api())
        _login_task = asyncio.create_task(poll_device_login(api(), _login_flow))
    return {
        "status": "pending",
        "verificationUri": _login_flow["verificationUri"],
        "userCode": _login_flow["userCode"],
        "verificationUriComplete": _login_flow["verificationUriComplete"],
        "message": f"Abre {_login_flow['verificationUriComplete']} (o entra a {_login_flow['verificationUri']} "
        f"e ingresa el código {_login_flow['userCode']}), inicia sesión y autoriza. Luego vuelve a llamar login.",
    }


@mcp.prompt(name="login", description="Iniciar sesión en Orbits")
def login_prompt() -> str:
    return (
        "Llama la tool `login` del servidor orbits. Si devuelve status pending, muestra al usuario el enlace "
        "verificationUriComplete y el código userCode, y pídele que inicie sesión y autorice en el navegador; "
        "cuando confirme, vuelve a llamar `login`. Si devuelve status ok, dile con qué usuario y rol quedó la sesión."
    )


@mcp.resource("orbits://docs/import-format", mime_type="text/markdown")
async def import_format() -> str:
    """Formato del bundle de importación de tests (test.json + images/)."""
    # Served by the API itself so it always matches the deployed version; public, no login needed.
    r = await api().http.get("/test/import-format")
    raise_for_api(r)
    return r.text


@mcp.tool(annotations=READ_ONLY)
async def whoami() -> dict:
    """Usuario autenticado en Orbits (id, email, nombre, rol) y URL de la API."""
    claims = jwt_claims(await api().authenticate())
    return {
        "userId": int(claims["sub"]),
        "email": claims.get("email"),
        "name": " ".join(filter(None, [claims.get("firstName"), claims.get("lastName")])),
        "role": claims.get("role"),
        "url": api().url,
    }


@mcp.tool(annotations=READ_ONLY)
async def list_courses(search: str | None = None) -> dict:
    """Lista los cursos accesibles para el usuario.

    Args:
        search: filtro opcional por nombre (coincidencia parcial).
    """
    return await api().call("GET", "/courses", {"name": search})


@mcp.tool(annotations=READ_ONLY)
async def course_topics(course_id: int) -> list[dict]:
    """Temas (topics) de un curso."""
    return await api().call("GET", f"/course/{course_id}/topics")


@mcp.tool(annotations=READ_ONLY)
async def list_tests(course_id: int | None = None, name: str | None = None) -> dict:
    """Lista tests, opcionalmente filtrados por curso y/o nombre (coincidencia parcial)."""
    return await api().call("GET", "/tests", {"courseId": course_id, "edutestName": name})


@mcp.tool(annotations=READ_ONLY)
async def get_test(test_id: int) -> dict:
    """Detalle de un test y todas sus preguntas (con solución e imagen)."""
    test = await api().call("GET", f"/test/{test_id}")
    questions, page = [], 1
    while True:
        res = await api().call(
            "GET", f"/test/{test_id}/questions", {"page": page, "perPage": 100, "include": "full"}
        )
        questions += res["items"]
        if page >= res["total_pages"]:  # PaginatedResponse de la API no usa camelCase
            return {"test": test, "questions": questions}
        page += 1


class AnswerIn(TypedDict):
    answerText: str
    isCorrect: bool
    feedback: NotRequired[str]


QuestionType = Literal[
    "single_choice", "multiple_choice", "true_false", "short_text", "numeric", "cloze", "matrix",
    "sequence", "classify", "match", "text_edit", "canvas", "extended",
]


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
async def update_question(
    question_id: int,
    question_text: str | None = None,
    step_by_step_solution: str | None = None,
    difficulty: Literal["Easy", "Medium", "Hard"] | None = None,
    question_type: QuestionType | None = None,
    config: dict | None = None,
    answers: list[AnswerIn] | None = None,
) -> dict:
    """Corrige una pregunta existente (lo omitido no cambia).

    Reemplaza el valor completo del campo: parte del valor actual (get_test) y conserva saltos de línea
    e indentación del código. config y answers siguen orbits://docs/import-format §3.6: answers solo en
    single_choice/multiple_choice (reemplaza todas las alternativas), config en los demás formatos.
    Al cambiar question_type envía también su config o answers (de selección a otro formato: answers=[]).
    Los alumnos ven el cambio de inmediato; las notas no cambian.
    """
    body = {
        "questionText": question_text,
        "stepByStepSolution": step_by_step_solution,
        "difficulty": difficulty,
        "questionType": question_type,
        "config": config,
        "answers": answers,
    }
    body = {k: v for k, v in body.items() if v is not None}
    if not body:
        raise ToolError("Indica al menos un campo a cambiar.")
    return await api().call("PUT", f"/question/{question_id}", json=body)


async def _upload(
    path: str, test: dict, image_paths: dict[str, str] | None, images: dict[str, str] | None, data: dict | None = None
) -> dict:
    if image_paths:
        _local_files_allowed()
    zip_bytes = build_bundle(test, image_paths, images)
    r = await api().request("POST", path, files={"file": ("test.zip", zip_bytes, "application/zip")}, data=data)
    if r.status_code == 400 and r.headers.get("content-type", "").startswith("application/json"):
        body = r.json()
        if isinstance(body, list):  # [{path, message}]: el modelo debe corregir y reintentar
            return {"ok": False, "problems": body}
    raise_for_api(r)
    started = r.json()
    test_id, job_id = started["edutestId"], started["jobId"]
    deadline = time.monotonic() + IMPORT_TIMEOUT
    while True:
        job = await api().call("GET", f"/test/{test_id}/import-job")
        done = job["jobId"] == job_id and job["status"] != "RUNNING"
        if done or time.monotonic() > deadline:
            break
        await asyncio.sleep(POLL_SECONDS)
    result = {"ok": done and job["status"] == "COMPLETED", "testId": test_id, "status": job["status"] if done else "RUNNING"}
    if done and job.get("error"):
        result["problems"] = job["error"]
    if not done:
        result["message"] = "La importación sigue en curso; revisa más tarde con get_test."
    return result


@mcp.tool(annotations=WRITE)
async def import_test(
    course_id: int, test: dict, image_paths: dict[str, str] | None = None, images: dict[str, str] | None = None
) -> dict:
    """Crea un test nuevo (BORRADOR, no publicado) en un curso a partir de un test.json.

    Lee antes orbits://docs/import-format. Si ok=false con problems, corrígelos y reintenta.

    Args:
        course_id: curso destino.
        test: contenido de test.json (formatVersion 1).
        image_paths: (solo instalación local) ruta en el bundle (p. ej. "images/q1.png") -> ruta local del archivo.
        images: ruta en el bundle (p. ej. "images/q1.png") -> contenido del archivo en base64.
    """
    return await _upload("/test/import", test, image_paths, images, {"courseId": str(course_id)})


@mcp.tool(annotations=WRITE)
async def append_questions(
    test_id: int, test: dict, image_paths: dict[str, str] | None = None, images: dict[str, str] | None = None
) -> dict:
    """Agrega preguntas a un test existente (mismo formato test.json; solo se leen formatVersion y questionSets).

    Args:
        test_id: test destino.
        test: contenido de test.json.
        image_paths: (solo instalación local) ruta en el bundle -> ruta local del archivo.
        images: ruta en el bundle -> contenido del archivo en base64.
    """
    return await _upload(f"/test/{test_id}/import", test, image_paths, images)


@mcp.tool(annotations=READ_ONLY)
async def export_test(test_id: int, save_zip_to: str | None = None) -> dict:
    """Exporta un test en formato de importación: devuelve test.json y los nombres de sus imágenes.

    Args:
        test_id: test a exportar.
        save_zip_to: (solo instalación local) ruta donde guardar el .zip completo (con imágenes).
    """
    r = await api().request("GET", f"/test/{test_id}/export")
    raise_for_api(r)
    result = {}
    if save_zip_to:
        _local_files_allowed()
        path = Path(save_zip_to).expanduser()
        path.write_bytes(r.content)
        result["savedTo"] = str(path)
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        result["test"] = json.loads(z.read("test.json"))
        result["images"] = [n for n in z.namelist() if n != "test.json" and not n.endswith("/")]
    return result


@mcp.tool(annotations=READ_ONLY)
async def export_course(course_id: int, save_dir: str | None = None) -> dict:
    """Respaldo de todos los tests de un curso (publicados o no): un .zip reimportable por test (test.json + images/).

    En remoto devuelve downloadUrl: un .zip con los .zip de cada test. Descárgalo tú mismo de inmediato
    (p. ej. `curl -fL -o <carpeta>/curso-<id>.zip "<downloadUrl>"` y luego descomprímelo) en save_dir si lo
    indicaron, o en la carpeta de trabajo. Vale 15 minutos y da acceso a las respuestas: no lo publiques ni
    lo muestres salvo que no puedas descargarlo.

    Args:
        course_id: curso a respaldar.
        save_dir: carpeta donde dejar los .zip. En local el servidor los guarda ahí (obligatorio); en remoto es
            el destino donde debes descargar downloadUrl.
    """
    client = api()
    if pat := _remote_pat():
        tests = (await client.call("GET", "/tests", {"courseId": course_id}))["tests"]
        return {
            "downloadUrl": mcp.auth.new_download(pat, course_id),
            "expiresInSeconds": DOWNLOAD_TTL,
            "tests": [
                {"testId": t["edutestId"], "name": t["edutestName"], "published": t["published"], "questions": t["numQuestions"]}
                for t in tests
            ],
        }
    if not save_dir:
        raise ToolError("Indica save_dir: la carpeta local donde guardar los .zip.")
    dest = Path(save_dir).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    async for t, name, data in course_bundles(client, course_id):
        (dest / name).write_bytes(data)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            doc = json.loads(z.read("test.json"))
            images = sum(1 for n in z.namelist() if n.startswith("images/") and not n.endswith("/"))
        saved.append({
            "testId": t["edutestId"], "name": t["edutestName"], "published": t["published"], "file": name,
            "questions": sum(len(s.get("questions", [])) for s in doc.get("questionSets", [])), "images": images,
        })
    return {"savedTo": str(dest), "tests": saved}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
async def set_test_published(test_id: int, published: bool) -> dict:
    """Publica (visible para los alumnos) o despublica un test. Úsalo SOLO si el usuario lo pide explícitamente."""
    return await api().call("PATCH", f"/test/{test_id}/publish", json={"published": published})


@mcp.tool(annotations=READ_ONLY)
async def test_results(test_id: int) -> dict:
    """Resultados agregados de un test (monitor)."""
    return await api().call("GET", f"/monitor/test/{test_id}")


@mcp.tool(annotations=READ_ONLY)
async def course_results(course_id: int) -> dict:
    """Resultados agregados de un curso (monitor)."""
    return await api().call("GET", f"/monitor/course/{course_id}")


@mcp.tool(annotations=READ_ONLY)
async def student_results(student_id: int) -> dict:
    """Resultados de un alumno en sus cursos (monitor)."""
    return await api().call("GET", f"/monitor/student/{student_id}")


@mcp.tool(annotations=READ_ONLY)
async def tag_summary(tag_id: int) -> dict:
    """Resumen de resultados de un tag (grupo de alumnos/cursos)."""
    return await api().call("GET", f"/monitor/tag/{tag_id}/summary")


@mcp.tool(annotations=READ_ONLY)
async def list_attempts(
    test_id: int | None = None,
    course_id: int | None = None,
    student_id: int | None = None,
    min_score: int | None = None,
    max_score: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[dict]:
    """Intentos de tests con filtros opcionales.

    Args:
        start_date: fecha ISO 8601 con zona (p. ej. 2026-03-01T00:00:00Z).
        end_date: fecha ISO 8601 con zona.
    """
    return await api().call(
        "GET",
        "/attempts",
        {
            "edutest_id": test_id,
            "course_id": course_id,
            "student_id": student_id,
            "min_score": min_score,
            "max_score": max_score,
            "start_date": start_date,
            "end_date": end_date,
        },
    )


from . import admin, content  # noqa: E402,F401  registran sus tools en `mcp`
