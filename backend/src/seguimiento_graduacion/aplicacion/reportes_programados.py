import logging
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.autenticacion.infraestructura.modelos import User
from src.core.config import settings
from src.inscripcion.infrastructure.models import Cohorte, Legajo
from src.seguimiento_graduacion.infraestructura.modelos import (
    PlanGraduacion,
    SemaforoGraduacion,
)
from src.shared.auditoria.modelos import EventoAuditoria
from src.shared.auditoria.servicio import registrar_evento_auditoria
from src.shared.correo.cliente_smtp import enviar_mensaje_correo
from src.shared.http.excel import generar_excel

_LOGGER = logging.getLogger(__name__)
_ZONA_AR = timezone(timedelta(hours=-3))
_CARRERAS_ORDEN = ("Especialización", "Maestría", "Doctorado")
ACCION_REPORTE_PROGRAMADO = "enviar_reporte_programado_conduccion"


def calcular_estadisticas_conduccion(
    session: Session,
    *,
    cohorte_id: UUID | None = None,
    carrera: str | None = None,
    ultimos_anios: int | None = None,
    anio_referencia: int | None = None,
) -> dict[str, Any]:
    """Calcula métricas de conducción globales, por cohorte y por tipo de carrera."""
    consulta_cohortes = select(Cohorte).order_by(Cohorte.anio.asc())
    if cohorte_id is not None:
        consulta_cohortes = consulta_cohortes.where(Cohorte.id == cohorte_id)
    elif ultimos_anios is not None:
        anio_base = anio_referencia or date.today().year
        consulta_cohortes = consulta_cohortes.where(Cohorte.anio >= anio_base - ultimos_anios + 1)

    cohortes = {c.id: c for c in session.scalars(consulta_cohortes)}

    consulta_legajos = select(Legajo)
    if cohorte_id is not None:
        consulta_legajos = consulta_legajos.where(Legajo.cohorte_id == cohorte_id)
    elif ultimos_anios is not None:
        if cohortes:
            consulta_legajos = consulta_legajos.where(Legajo.cohorte_id.in_(cohortes.keys()))
        else:
            consulta_legajos = consulta_legajos.where(Legajo.cohorte_id.is_(None))

    legajos = [
        legajo
        for legajo in session.scalars(consulta_legajos)
        if carrera is None or carrera in legajo.carreras
    ]

    estados_desgranamiento = {"Baja", "Vencido", "Rechazado"}
    estados_retenidos = {"Activo", "En Riesgo", "Graduado", "Completado"}

    por_cohorte_map: dict[UUID, list[Legajo]] = {cid: [] for cid in cohortes}
    for legajo in legajos:
        if legajo.cohorte_id in por_cohorte_map:
            por_cohorte_map[legajo.cohorte_id].append(legajo)

    por_cohorte: list[dict[str, Any]] = []
    for cid, cohorte in cohortes.items():
        grupo = por_cohorte_map[cid]
        total = len(grupo)
        graduados = sum(1 for item in grupo if item.estado == "Graduado")
        activos = sum(1 for item in grupo if item.estado in {"Activo", "En Riesgo"})
        desgranados = sum(1 for item in grupo if item.estado in estados_desgranamiento)
        retenidos = sum(1 for item in grupo if item.estado in estados_retenidos)
        por_cohorte.append(
            {
                "cohorte_id": cid,
                "cohorte_nombre": cohorte.nombre,
                "anio": cohorte.anio,
                "total_inscriptos": total,
                "activos": activos,
                "graduados": graduados,
                "desgranamiento_cantidad": desgranados,
                "tasa_retencion": round((retenidos / total) * 100, 1) if total else 0.0,
                "desgranamiento": round((desgranados / total) * 100, 1) if total else 0.0,
            }
        )

    total_inscriptos = len(legajos)
    total_graduados = sum(1 for item in legajos if item.estado == "Graduado")
    total_desgranados = sum(1 for item in legajos if item.estado in estados_desgranamiento)
    total_retenidos = sum(1 for item in legajos if item.estado in estados_retenidos)

    ids_graduados = {str(item.id): item for item in legajos if item.estado == "Graduado"}
    fecha_grad_por_legajo: dict[str, datetime] = {}
    if ids_graduados:
        eventos_grad = list(
            session.scalars(
                select(EventoAuditoria)
                .where(
                    EventoAuditoria.tipo_recurso == "legajo",
                    EventoAuditoria.id_recurso.in_(ids_graduados.keys()),
                )
                .order_by(EventoAuditoria.creado_en.desc())
            )
        )
        for evento in eventos_grad:
            if (
                evento.id_recurso
                and evento.id_recurso not in fecha_grad_por_legajo
                and (evento.detalles or {}).get("estado_nuevo") == "Graduado"
            ):
                fecha_grad_por_legajo[evento.id_recurso] = evento.creado_en

    def _duracion_dias(legajo: Legajo) -> float | None:
        fecha_fin = fecha_grad_por_legajo.get(str(legajo.id))
        if fecha_fin is None:
            return None
        inicio = legajo.fecha_inscripcion
        if inicio.tzinfo is None:
            inicio = inicio.replace(tzinfo=timezone.utc)
        if fecha_fin.tzinfo is None:
            fecha_fin = fecha_fin.replace(tzinfo=timezone.utc)
        return max(0.0, (fecha_fin - inicio).total_seconds() / 86400)

    duraciones_globales = [
        duracion
        for legajo in ids_graduados.values()
        if (duracion := _duracion_dias(legajo)) is not None
    ]
    promedio_dias = (
        round(sum(duraciones_globales) / len(duraciones_globales), 1)
        if duraciones_globales
        else None
    )

    carreras_objetivo = [carrera] if carrera is not None else list(_CARRERAS_ORDEN)
    por_carrera: list[dict[str, Any]] = []
    for tipo_carrera in carreras_objetivo:
        graduados_carrera = [
            legajo for legajo in ids_graduados.values() if tipo_carrera in legajo.carreras
        ]
        duraciones_carrera = [
            duracion
            for legajo in graduados_carrera
            if (duracion := _duracion_dias(legajo)) is not None
        ]
        por_carrera.append(
            {
                "carrera": tipo_carrera,
                "total_graduados": len(graduados_carrera),
                "promedio_dias": (
                    round(sum(duraciones_carrera) / len(duraciones_carrera), 1)
                    if duraciones_carrera
                    else None
                ),
            }
        )

    ids_legajos_filtrados = {item.id for item in legajos}
    en_riesgo = 0
    if ids_legajos_filtrados:
        filas_riesgo = session.execute(
            select(SemaforoGraduacion.legajo_id, SemaforoGraduacion.carrera)
            .join(Legajo, Legajo.id == SemaforoGraduacion.legajo_id)
            .join(
                PlanGraduacion,
                (PlanGraduacion.cohorte_id == Legajo.cohorte_id)
                & (PlanGraduacion.carrera == SemaforoGraduacion.carrera),
            )
            .where(
                SemaforoGraduacion.estado == "ROJO",
                Legajo.estado == "Activo",
                PlanGraduacion.confirmado.is_(True),
                PlanGraduacion.requiere_recalculo.is_(False),
                SemaforoGraduacion.legajo_id.in_(ids_legajos_filtrados),
            )
        )
        en_riesgo = sum(
            1
            for _, carrera_semaforo in filas_riesgo
            if carrera is None or carrera_semaforo == carrera
        )

    return {
        "total_inscriptos": total_inscriptos,
        "total_graduados": total_graduados,
        "tasa_retencion": round((total_retenidos / total_inscriptos) * 100, 1) if total_inscriptos else 0.0,
        "desgranamiento": round((total_desgranados / total_inscriptos) * 100, 1) if total_inscriptos else 0.0,
        "promedio_tiempo_graduacion_dias": promedio_dias,
        "estudiantes_en_riesgo": en_riesgo,
        "por_cohorte": por_cohorte,
        "por_carrera": por_carrera,
    }


def construir_excel_conduccion(
    session: Session,
    *,
    cohorte_id: UUID | None = None,
    carrera: str | None = None,
    ultimos_anios: int | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Construye el archivo .xlsx de conducción y retorna sus bytes junto al resumen."""
    datos = calcular_estadisticas_conduccion(
        session,
        cohorte_id=cohorte_id,
        carrera=carrera,
        ultimos_anios=ultimos_anios,
    )
    filas = [
        [
            "Cohorte",
            "Año",
            "Inscriptos",
            "Activos",
            "Graduados",
            "Desgranados",
            "Tasa de retención (%)",
            "Desgranamiento (%)",
        ]
    ]
    for item in datos["por_cohorte"]:
        filas.append(
            [
                item["cohorte_nombre"],
                str(item["anio"]),
                str(item["total_inscriptos"]),
                str(item["activos"]),
                str(item["graduados"]),
                str(item["desgranamiento_cantidad"]),
                f"{item['tasa_retencion']:.1f}%",
                f"{item['desgranamiento']:.1f}%",
            ]
        )

    cohorte_obj = session.get(Cohorte, cohorte_id) if cohorte_id is not None else None
    metadatos = {
        "Cohorte filtrada": cohorte_obj.nombre if cohorte_obj is not None else "Todas",
        "Ventana temporal": f"Últimos {ultimos_anios} años" if ultimos_anios and cohorte_id is None else "Histórico completo",
        "Carrera filtrada": carrera or "Todas",
        "Total inscriptos": str(datos["total_inscriptos"]),
        "Total graduados": str(datos["total_graduados"]),
        "Tasa de retención global": f"{datos['tasa_retencion']:.1f}%",
        "Desgranamiento global": f"{datos['desgranamiento']:.1f}%",
        "Promedio tiempo de graduación (días)": (
            f"{datos['promedio_tiempo_graduacion_dias']:.1f}"
            if datos["promedio_tiempo_graduacion_dias"] is not None
            else "N/D"
        ),
        "Estudiantes en riesgo (Rojo)": str(datos["estudiantes_en_riesgo"]),
    }
    for item_carrera in datos["por_carrera"]:
        clave = f"Prom. graduación {item_carrera['carrera']} (días)"
        metadatos[clave] = (
            f"{item_carrera['promedio_dias']:.1f} ({item_carrera['total_graduados']} grad.)"
            if item_carrera["promedio_dias"] is not None
            else f"N/D ({item_carrera['total_graduados']} grad.)"
        )

    archivo_io = generar_excel(filas, "Estadísticas", metadatos=metadatos)
    return archivo_io.getvalue(), datos


def _periodo_semanal(ahora: datetime) -> str:
    fecha_local = ahora.astimezone(_ZONA_AR).date()
    iso = fecha_local.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _ya_enviado_en_periodo(session: Session, periodo: str) -> bool:
    eventos = session.scalars(
        select(EventoAuditoria)
        .where(EventoAuditoria.accion == ACCION_REPORTE_PROGRAMADO)
        .order_by(EventoAuditoria.creado_en.desc())
        .limit(50)
    )
    return any((evento.detalles or {}).get("periodo") == periodo for evento in eventos)


def ejecutar_reporte_programado_conduccion(
    session: Session,
    *,
    ahora: datetime | None = None,
    forzar: bool = False,
    id_actor: UUID | None = None,
    rol_actor: str = "SISTEMA",
) -> dict[str, Any]:
    """Genera el reporte Excel semanal de conducción, lo guarda en storage y lo envía por SMTP."""
    ahora = ahora or datetime.now(timezone.utc)
    if ahora.utcoffset() is None:
        raise ValueError("La fecha actual debe incluir zona horaria")

    periodo = _periodo_semanal(ahora)
    if not forzar and _ya_enviado_en_periodo(session, periodo):
        return {
            "ejecutado": False,
            "periodo": periodo,
            "motivo": "ya_enviado_en_periodo",
            "archivo": None,
            "destinatarios": 0,
        }

    contenido_excel, datos = construir_excel_conduccion(
        session,
        ultimos_anios=settings.reporte_conduccion_ultimos_anios,
    )

    fecha_local = ahora.astimezone(_ZONA_AR).date()
    nombre_archivo = f"reporte-conduccion-{fecha_local.isoformat()}.xlsx"
    ruta_relativa = Path("reportes") / nombre_archivo
    destino = Path(settings.storage_path) / ruta_relativa
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(contenido_excel)

    destinatarios = list(
        session.scalars(
            select(User.email).where(
                User.role.in_(("COORDINADOR", "ADMIN")),
                User.is_active.is_(True),
            )
        )
    )

    enviados = 0
    for destinatario in destinatarios:
        mensaje = EmailMessage()
        mensaje["From"] = settings.email_from
        mensaje["To"] = destinatario
        mensaje["Subject"] = f"Reporte semanal de Conducción ({periodo})"
        mensaje.set_content(
            "Se adjunta el reporte automático de estadísticas de Conducción (Módulo D).\n\n"
            f"- Período: {periodo}\n"
            f"- Total inscriptos: {datos['total_inscriptos']}\n"
            f"- Total graduados: {datos['total_graduados']}\n"
            f"- Tasa de retención: {datos['tasa_retencion']:.1f}%\n"
            f"- Desgranamiento: {datos['desgranamiento']:.1f}%\n"
            f"- Estudiantes en riesgo (Rojo): {datos['estudiantes_en_riesgo']}\n"
        )
        mensaje.add_attachment(
            contenido_excel,
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=nombre_archivo,
        )
        try:
            enviar_mensaje_correo(mensaje)
            enviados += 1
        except (OSError, smtplib.SMTPException):
            _LOGGER.exception(
                "No se pudo enviar el reporte programado de conducción a %s",
                destinatario,
            )

    registrar_evento_auditoria(
        session,
        accion=ACCION_REPORTE_PROGRAMADO,
        tipo_recurso="reporte",
        id_actor=id_actor,
        rol_actor=rol_actor,
        detalles={
            "periodo": periodo,
            "archivo": ruta_relativa.as_posix(),
            "destinatarios": enviados,
            "forzado": forzar,
            "total_inscriptos": datos["total_inscriptos"],
        },
    )
    session.commit()

    return {
        "ejecutado": True,
        "periodo": periodo,
        "motivo": None,
        "archivo": ruta_relativa.as_posix(),
        "destinatarios": enviados,
    }
