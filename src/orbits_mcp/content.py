"""Tools de contenido y docencia: tests, preguntas, contextos, corrección con pauta, temas, documentos y alumnos.

Las usa cualquier docente según sus roles de curso (la API valida cada permiso). Borrar o recorregir
pide confirmación como en admin.py.
"""

import base64
import binascii
import mimetypes
from typing import Literal, TypedDict

from fastmcp import Context
from fastmcp.dependencies import CurrentContext
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import admin  # módulo, no nombres: admin y content se importan mutuamente vía server
from .client import jwt_claims
from .server import AnswerIn, QuestionType, api, mcp

READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
EDIT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True)
IRREVERSIBLE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)

Difficulty = Literal["Easy", "Medium", "Hard"]
ContextType = Literal["TEXT", "IMAGE", "CODE", "DATA", "SCENARIO", "OTHER"]
_IMAGE_TYPES = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg", b"GIF87a": "image/gif", b"GIF89a": "image/gif"}


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _decode(content: str, field: str) -> bytes:
    try:
        return base64.b64decode(content, validate=True)
    except binascii.Error as e:
        raise ToolError(f"{field} no es base64 válido.") from e


async def _put_signed(url: str, data: bytes, content_type: str, what: str, retry_tool: str) -> None:
    """Sube al enlace firmado de S3 que entrega la API (la subida la hace este servidor, no el cliente)."""
    r = await api().http.put(url, content=data, headers={"Content-Type": content_type})
    if r.is_error:
        raise ToolError(f"No se pudo subir el archivo (HTTP {r.status_code}); {what}. Vuelve a llamar {retry_tool} con el mismo archivo.")


async def _set_image(kind: Literal["question", "context"], item_id: int, image: str, file_name: str) -> dict:
    data = _decode(image, "image")
    content_type = next((t for magic, t in _IMAGE_TYPES.items() if data.startswith(magic)), None)
    if content_type is None:  # validar antes de pedir el enlace: la API cambia la imagen al entregarlo
        raise ToolError("image debe ser un PNG, JPG o GIF.")
    link = await api().call("POST", f"/{kind}/{item_id}/request-upload-image", json={"fileName": file_name, "fileSize": len(data)})
    label = "la pregunta" if kind == "question" else "el contexto"
    await _put_signed(link["url"], data, content_type, f"{label} {item_id} quedó sin imagen visible", f"set_{kind}_image")
    return {f"{kind}Id": item_id, "bytes": len(data), "contentType": content_type}


async def _confirm(ctx: Context | None, action: str, args: dict, summary: str, confirm_token: str | None):
    return await admin._confirm(ctx, jwt_claims(await api().authenticate()), action, args, summary, confirm_token)


# --- Tests ----------------------------------------------------------------------------------


class QuestionSetIn(TypedDict):
    topicId: int
    numberOfQuestions: int
    numberOfPoolQuestions: int


@mcp.tool(annotations=WRITE)
async def create_test(
    course_id: int,
    name: str,
    mode: Literal["Test", "Training"] = "Test",
    description: str | None = None,
    time_limit: int | None = None,
    available_from: str | None = None,
    available_until: str | None = None,
    question_sets: list[QuestionSetIn] | None = None,
    review_before_finish: bool = True,
    edubits_enabled: bool | None = None,
    coins_per_question: int | None = None,
    max_edubits_per_student: int | None = None,
) -> dict:
    """Crea un test vacío (o de banco por temas con question_sets). Para un test con sus preguntas usa import_test.

    El modo (Test = evaluación, Training = entrenamiento con corrección al responder) NO se puede cambiar después.

    Args:
        time_limit: minutos. available_from/available_until: fechas ISO UTC.
        question_sets: por tema, cuántas preguntas toca cada alumno (numberOfQuestions) de un banco de numberOfPoolQuestions.
    """
    return await api().call("POST", "/test", json=_drop_none({
        "courseId": course_id, "name": name, "mode": mode, "description": description, "timeLimit": time_limit,
        "availableFrom": available_from, "availableUntil": available_until, "questionSets": question_sets or [],
        "reviewBeforeFinish": review_before_finish, "edubitsEnabled": edubits_enabled,
        "coinsPerQuestion": coins_per_question, "maxEdubitsPerStudent": max_edubits_per_student,
    }))


@mcp.tool(annotations=EDIT)
async def update_test(
    test_id: int,
    name: str | None = None,
    description: str | None = None,
    time_limit: int | None = None,
    available_from: str | None = None,
    available_to: str | None = None,
    edubits_enabled: bool | None = None,
    coins_per_question: int | None = None,
    max_edubits_per_student: int | None = None,
    remove_max_edubits_per_student: bool = False,
    fixed_order: bool | None = None,
    read_aloud: bool | None = None,
) -> dict:
    """Cambia la configuración de un test (lo omitido no cambia). El modo no se puede cambiar.

    Args:
        time_limit: minutos. available_from/available_to: fechas ISO UTC.
        remove_max_edubits_per_student: quita el tope de edubits por alumno.
        fixed_order: todos los alumnos reciben las mismas preguntas en el orden del editor.
        read_aloud: muestra el botón «escuchar» que lee el enunciado.
    """
    body = _drop_none({
        "edutestName": name, "description": description, "timeLimit": time_limit, "availableFrom": available_from,
        "availableTo": available_to, "edubitsEnabled": edubits_enabled, "coinsPerQuestion": coins_per_question,
        "maxEdubitsPerStudent": max_edubits_per_student, "fixedOrder": fixed_order, "readAloud": read_aloud,
    })
    if remove_max_edubits_per_student:
        body["maxEdubitsPerStudent"] = None  # null explícito: la API quita el tope
    if not body:
        raise ToolError("Indica al menos un campo a cambiar.")
    return await api().call("PATCH", f"/test/{test_id}", json=body)


@mcp.tool(annotations=IRREVERSIBLE)
async def delete_test(test_id: int, confirm_token: str | None = None, ctx: Context = CurrentContext()) -> dict:
    """Borra un test (deja de aparecer; la API no permite restaurarlo). Pide confirmación."""
    test = await api().call("GET", f"/test/{test_id}")
    summary = f"Borrar el test {test_id} «{test.get('edutestName')}» del curso {test.get('courseId')}."
    if pending := await _confirm(ctx, "delete_test", {"test_id": test_id}, summary, confirm_token):
        return pending
    await api().call("DELETE", f"/test/{test_id}")
    return {"ok": True, "deleted": {"testId": test_id, "name": test.get("edutestName")}}


@mcp.tool(annotations=READ)
async def test_question_sets(test_id: int) -> list[dict]:
    """Los question sets (uno por tema) de un test, con su id: lo piden create_question y create_context."""
    return await api().call("GET", f"/test/{test_id}/question-sets")


@mcp.tool(annotations=EDIT)
async def reorder_questions(test_id: int, question_ids: list[int]) -> dict:
    """Fija el orden de las preguntas de un test: question_ids en el orden nuevo (todas deben ser del test)."""
    await api().call("PUT", f"/test/{test_id}/questions/order", json={"questionIds": question_ids})
    return {"ok": True, "testId": test_id, "order": question_ids}


# --- Preguntas ------------------------------------------------------------------------------


@mcp.tool(annotations=READ)
async def get_question(question_id: int) -> dict:
    """Una pregunta con su clave, solución, imagen y contexto."""
    return await api().call("GET", f"/question/{question_id}")


@mcp.tool(annotations=WRITE)
async def create_question(
    question_text: str,
    difficulty: Difficulty,
    question_set_id: int | None = None,
    test_id: int | None = None,
    topic_id: int | None = None,
    question_type: QuestionType = "single_choice",
    answers: list[AnswerIn] | None = None,
    config: dict | None = None,
    step_by_step_solution: str | None = None,
    context_id: int | None = None,
) -> dict:
    """Crea una pregunta suelta en un test. Para varias a la vez usa append_questions.

    Indica question_set_id (de test_question_sets) o test_id + topic_id (crea el set si falta).
    config y answers siguen orbits://docs/import-format §3.6: answers solo en selección, config en los demás.
    """
    if question_set_id is None and (test_id is None or topic_id is None):
        raise ToolError("Indica question_set_id, o test_id y topic_id.")
    return await api().call("POST", "/question", json=_drop_none({
        "questionText": question_text, "difficulty": difficulty, "questionSetId": question_set_id,
        "edutestId": test_id, "topicId": topic_id, "questionType": question_type, "answers": answers or [],
        "config": config, "stepByStepSolution": step_by_step_solution, "contextId": context_id,
    }))


@mcp.tool(annotations=IRREVERSIBLE)
async def delete_question(question_id: int, confirm_token: str | None = None, ctx: Context = CurrentContext()) -> dict:
    """Borra una pregunta. Pide confirmación."""
    q = await api().call("GET", f"/question/{question_id}")
    summary = f"Borrar la pregunta {question_id}: «{(q.get('questionText') or '')[:200]}»."
    if pending := await _confirm(ctx, "delete_question", {"question_id": question_id}, summary, confirm_token):
        return pending
    await api().call("DELETE", f"/question/{question_id}")
    return {"ok": True, "deleted": question_id}


@mcp.tool(annotations=IRREVERSIBLE)
async def regrade_question(question_id: int, confirm_token: str | None = None, ctx: Context = CurrentContext()) -> dict:
    """Vuelve a corregir todas las respuestas ya entregadas de una pregunta con su clave actual (tras update_question).

    Reescribe los puntajes de intentos terminados. Pide confirmación.
    """
    summary = f"Recorregir con la clave actual todas las respuestas entregadas de la pregunta {question_id} y recalcular sus puntajes."
    if pending := await _confirm(ctx, "regrade_question", {"question_id": question_id}, summary, confirm_token):
        return pending
    return await api().call("POST", f"/question/{question_id}/regrade")


@mcp.tool(annotations=EDIT)
async def set_question_image(question_id: int, image: str, file_name: str = "image.png") -> dict:
    """Reemplaza (o agrega) la imagen de una pregunta existente; id, clave, orden y notas no cambian.

    Los alumnos ven la imagen nueva de inmediato. Para la imagen de un contexto compartido usa set_context_image.

    Args:
        image: contenido del archivo PNG, JPG o GIF en base64.
        file_name: nombre del archivo (solo referencia).
    """
    return await _set_image("question", question_id, image, file_name)


# --- Contextos (texto o imagen que comparten varias preguntas) -------------------------------


@mcp.tool(annotations=READ)
async def get_context(context_id: int) -> dict:
    """Un contexto compartido: tipo, título, descripción, contenido e imagen."""
    return await api().call("GET", f"/context/{context_id}")


@mcp.tool(annotations=WRITE)
async def create_context(question_set_id: int, title: str, context_type: ContextType = "TEXT",
                         description: str | None = None, content: str | None = None) -> dict:
    """Crea un contexto en un question set (test_question_sets). Asígnalo con create_question(context_id=...).
    Para su imagen usa set_context_image."""
    return await api().call("POST", "/context", json={
        "questionSetId": question_set_id, "contextType": context_type, "title": title,
        "description": description, "content": content,
    })


@mcp.tool(annotations=EDIT)
async def update_context(context_id: int, title: str | None = None, context_type: ContextType | None = None,
                         description: str | None = None, content: str | None = None) -> dict:
    """Edita un contexto (lo omitido no cambia). Lo ven todas las preguntas que lo usan."""
    body = _drop_none({"title": title, "contextType": context_type, "description": description, "content": content})
    if not body:
        raise ToolError("Indica al menos un campo a cambiar.")
    return await api().call("PUT", f"/context/{context_id}", json=body)


@mcp.tool(annotations=EDIT)
async def set_context_image(context_id: int, image: str, file_name: str = "image.png") -> dict:
    """Reemplaza (o agrega) la imagen de un contexto compartido. PNG, JPG o GIF en base64."""
    return await _set_image("context", context_id, image, file_name)


# --- Corrección con pauta (preguntas extensas) ----------------------------------------------


@mcp.tool(annotations=READ)
async def pending_grading(test_id: int) -> list[dict]:
    """Respuestas extensas de un test que esperan corrección docente, con la respuesta del alumno y la pauta."""
    return await api().call("GET", f"/test/{test_id}/pending-grading")


@mcp.tool(annotations=EDIT)
async def grade_answer(attempt_id: int, question_id: int, levels: dict[str, int]) -> dict:
    """Corrige una respuesta extensa con la pauta: levels = {id del criterio: puntos del nivel elegido}.

    Todos los criterios deben llevar uno de sus niveles. Es correcta si el total llega al corte. Se puede volver
    a corregir (la anterior queda en el historial); si el intento terminó, su puntaje se recalcula.
    """
    return await api().call("PUT", f"/attempt/{attempt_id}/question/{question_id}/grade", json={"levels": levels})


# --- Temas y documentos del curso -----------------------------------------------------------


@mcp.tool(annotations=WRITE)
async def create_topic(course_id: int, name: str, description: str | None = None) -> dict:
    """Crea un tema (topic) en un curso. Revisa course_topics antes para no duplicar."""
    return await api().call("POST", f"/course/{course_id}/topic", json={"name": name, "description": description})


@mcp.tool(annotations=IRREVERSIBLE)
async def delete_topic(topic_id: int, force: bool = False, confirm_token: str | None = None,
                       ctx: Context = CurrentContext()) -> dict:
    """Borra un tema. Sin force falla si tiene preguntas; con force borra también sus preguntas. Pide confirmación."""
    summary = (f"Borrar el tema {topic_id}" + (" Y TODAS SUS PREGUNTAS y datos asociados." if force else
               " (solo si no tiene preguntas)."))
    if pending := await _confirm(ctx, "delete_topic", {"topic_id": topic_id, "force": force}, summary, confirm_token):
        return pending
    await api().call("DELETE", f"/course/topic/{topic_id}", {"force": str(force).lower()})
    return {"ok": True, "deleted": topic_id}


@mcp.tool(annotations=WRITE)
async def upload_document(content: str, file_name: str, course_id: int | None = None, topic_id: int | None = None,
                          is_public: bool = False) -> dict:
    """Sube un documento a un curso o a un tema (uno de los dos). is_public: lo pueden bajar los alumnos.

    Args:
        content: contenido del archivo en base64.
    """
    if (course_id is None) == (topic_id is None):
        raise ToolError("Indica course_id o topic_id (solo uno).")
    data = _decode(content, "content")
    target = {"Course": course_id} if course_id is not None else {"Topic": topic_id}
    link = await api().call("POST", "/document/request-upload-link", json={
        "filename": file_name, "contentLenght": len(data), "isPublic": is_public, "toAssociateWith": target,
    })
    content_type = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
    await _put_signed(link["url"], data, content_type, "el documento quedó registrado sin archivo", "upload_document")
    return {"ok": True, "fileName": file_name, "bytes": len(data), **target}


@mcp.tool(annotations=READ)
async def document_download_link(document_id: int) -> dict:
    """Enlace temporal para bajar un documento de un curso o tema."""
    return await api().call("GET", f"/document/download-link/{document_id}")


# --- Alumnos y monitores --------------------------------------------------------------------


SortBy = Literal["name", "last_activity"]


@mcp.tool(annotations=READ)
async def list_students(query: str | None = None, course_id: int | None = None, page: int = 1, per_page: int = 50,
                        sort_by: SortBy | None = None, sort_dir: Literal["asc", "desc"] | None = None) -> dict:
    """Alumnos visibles para el usuario (docente o admin), con búsqueda por nombre, nickname o correo."""
    return await api().call("GET", "/students", {"q": query, "courseId": course_id, "page": page, "perPage": per_page,
                                                 "sortBy": sort_by, "sortDir": sort_dir})


@mcp.tool(annotations=READ)
async def course_students(course_id: int, query: str | None = None, page: int = 1, per_page: int = 50,
                          sort_by: SortBy | None = None, sort_dir: Literal["asc", "desc"] | None = None) -> dict:
    """Alumnos de un curso con su avance."""
    return await api().call("GET", f"/course/{course_id}/students", {"q": query, "page": page, "perPage": per_page,
                                                                    "sortBy": sort_by, "sortDir": sort_dir})


@mcp.tool(annotations=READ)
async def monitor_tags(user_id: int | None = None) -> dict:
    """Tags asignadas a un monitor (sin user_id: las tuyas)."""
    return await api().call("GET", "/monitor/me/tags" if user_id is None else f"/monitor/{user_id}/tags")


@mcp.tool(annotations=READ)
async def monitor_students() -> list[dict]:
    """(Monitor) Los alumnos de tus tags."""
    return await api().call("GET", "/monitor/students")
