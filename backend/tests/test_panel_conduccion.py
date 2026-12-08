from collections.abc import Generator
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from main import app
from src.autenticacion.aplicacion.seguridad import create_token_pair
from src.autenticacion.infraestructura.modelos import User
from src.core.config import settings
from src.db.base import Base
from src.db.session import get_db
from src.inscripcion.infrastructure.models import Cohorte, Legajo
from src.seguimiento_graduacion.aplicacion import reportes_programados
from src.seguimiento_graduacion.aplicacion.reportes_programados import (
    ejecutar_reporte_programado_conduccion,
)
from src.shared.auditoria.modelos import EventoAuditoria

_EXCEL_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _cabecera(tokens: dict[str, str], rol: str = "COORDINADOR") -> dict[str, str]:
    return {"Authorization": tokens[rol]}


@pytest.fixture
def entorno_panel(
    tmp_path: Path,
) -> Generator[tuple[TestClient, Session, dict[str, str]], None, None]:
    motor = create_engine(f"sqlite:///{tmp_path / 'panel.db'}")
    Base.metadata.create_all(motor)
    session = Session(motor)

    anio_actual = date.today().year
    cohorte_antigua = Cohorte(anio=anio_actual - 4, nombre=f"Cohorte {anio_actual - 4}")
    cohorte_reciente_1 = Cohorte(anio=anio_actual - 2, nombre=f"Cohorte {anio_actual - 2}")
    cohorte_reciente_2 = Cohorte(anio=anio_actual, nombre=f"Cohorte {anio_actual}")

    usuarios = [
        User(email=f"{rol.lower()}@example.com", password_hash="sin-uso", role=rol)
        for rol in ("COORDINADOR", "CPR", "ADMIN")
    ]
    session.add_all([cohorte_antigua, cohorte_reciente_1, cohorte_reciente_2, *usuarios])
    session.flush()

    ahora = datetime.now(timezone.utc)
    legajo_antiguo = Legajo(
        cohorte_id=cohorte_antigua.id,
        estado="Graduado",
        carreras=["Especialización"],
        dni="10000001",
        apellido="Gómez",
        nombre="Luis",
        nacionalidad="Argentina",
        email="luis@example.com",
        email_alternativo="luis.alt@example.com",
        telefono_movil="123",
        domicilio="Calle 1",
        ciudad="La Plata",
        provincia="Buenos Aires",
        pais="Argentina",
        titulo_grado="Ingeniería",
        como_conocio="web",
        motivacion="Estudiar",
        fecha_inscripcion=ahora - timedelta(days=400),
    )
    legajo_esp = Legajo(
        cohorte_id=cohorte_reciente_1.id,
        estado="Graduado",
        carreras=["Especialización"],
        dni="10000002",
        apellido="Pérez",
        nombre="Ana",
        nacionalidad="Argentina",
        email="ana@example.com",
        email_alternativo="ana.alt@example.com",
        telefono_movil="123",
        domicilio="Calle 2",
        ciudad="La Plata",
        provincia="Buenos Aires",
        pais="Argentina",
        titulo_grado="Ingeniería",
        como_conocio="web",
        motivacion="Estudiar",
        fecha_inscripcion=ahora - timedelta(days=100),
    )
    legajo_mae = Legajo(
        cohorte_id=cohorte_reciente_2.id,
        estado="Graduado",
        carreras=["Maestría"],
        dni="10000003",
        apellido="Díaz",
        nombre="Sofía",
        nacionalidad="Argentina",
        email="sofia@example.com",
        email_alternativo="sofia.alt@example.com",
        telefono_movil="123",
        domicilio="Calle 3",
        ciudad="La Plata",
        provincia="Buenos Aires",
        pais="Argentina",
        titulo_grado="Ingeniería",
        como_conocio="web",
        motivacion="Estudiar",
        fecha_inscripcion=ahora - timedelta(days=200),
    )
    legajo_activo = Legajo(
        cohorte_id=cohorte_reciente_2.id,
        estado="Activo",
        carreras=["Doctorado"],
        dni="10000004",
        apellido="Ruiz",
        nombre="Marcos",
        nacionalidad="Argentina",
        email="marcos@example.com",
        email_alternativo="marcos.alt@example.com",
        telefono_movil="123",
        domicilio="Calle 4",
        ciudad="La Plata",
        provincia="Buenos Aires",
        pais="Argentina",
        titulo_grado="Ingeniería",
        como_conocio="web",
        motivacion="Estudiar",
        fecha_inscripcion=ahora - timedelta(days=30),
    )
    session.add_all([legajo_antiguo, legajo_esp, legajo_mae, legajo_activo])
    session.flush()

    session.add_all(
        [
            EventoAuditoria(
                accion="transicion_legajo",
                tipo_recurso="legajo",
                id_recurso=str(legajo_antiguo.id),
                detalles={"estado_nuevo": "Graduado"},
                creado_en=ahora,
            ),
            EventoAuditoria(
                accion="transicion_legajo",
                tipo_recurso="legajo",
                id_recurso=str(legajo_esp.id),
                detalles={"estado_nuevo": "Graduado"},
                creado_en=ahora,
            ),
            EventoAuditoria(
                accion="transicion_legajo",
                tipo_recurso="legajo",
                id_recurso=str(legajo_mae.id),
                detalles={"estado_nuevo": "Graduado"},
                creado_en=ahora,
            ),
        ]
    )

    tokens = {}
    for usuario in usuarios:
        token, _, _ = create_token_pair(session, usuario)
        tokens[usuario.role] = f"Bearer {token}"
    session.commit()

    def obtener_session() -> Generator[Session, None, None]:
        yield session

    app.dependency_overrides[get_db] = obtener_session
    try:
        with TestClient(app) as cliente:
            yield cliente, session, tokens
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_estadisticas_filtro_ultimos_3_anios_y_exportacion_excel(entorno_panel) -> None:
    cliente, _, tokens = entorno_panel
    anio_actual = date.today().year

    resp_historico = cliente.get("/api/v1/graduacion/estadisticas", headers=_cabecera(tokens))
    assert resp_historico.status_code == 200
    datos_hist = resp_historico.json()
    assert datos_hist["total_inscriptos"] == 4
    assert [c["anio"] for c in datos_hist["por_cohorte"]] == [
        anio_actual - 4,
        anio_actual - 2,
        anio_actual,
    ]

    resp_3_anios = cliente.get(
        "/api/v1/graduacion/estadisticas?ultimos_anios=3",
        headers=_cabecera(tokens),
    )
    assert resp_3_anios.status_code == 200
    datos_3 = resp_3_anios.json()
    assert datos_3["total_inscriptos"] == 3
    assert [c["anio"] for c in datos_3["por_cohorte"]] == [anio_actual - 2, anio_actual]

    excel = cliente.get(
        "/api/v1/graduacion/estadisticas/exportar?ultimos_anios=3",
        headers=_cabecera(tokens),
    )
    assert excel.status_code == 200
    assert excel.headers["content-type"].startswith(_EXCEL_MIME)
    with ZipFile(BytesIO(excel.content)) as archivo:
        assert "xl/worksheets/sheet1.xml" in archivo.namelist()
        assert "xl/worksheets/sheet2.xml" in archivo.namelist()
        hoja_1 = archivo.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert f"Cohorte {anio_actual - 4}" not in hoja_1
        assert f"Cohorte {anio_actual}" in hoja_1


def test_estadisticas_desglose_promedio_por_carrera(entorno_panel) -> None:
    cliente, _, tokens = entorno_panel
    resp = cliente.get(
        "/api/v1/graduacion/estadisticas?ultimos_anios=3",
        headers=_cabecera(tokens),
    )
    assert resp.status_code == 200
    por_carrera = {item["carrera"]: item for item in resp.json()["por_carrera"]}

    assert por_carrera["Especialización"]["total_graduados"] == 1
    assert por_carrera["Especialización"]["promedio_dias"] == pytest.approx(100.0, abs=0.5)
    assert por_carrera["Maestría"]["total_graduados"] == 1
    assert por_carrera["Maestría"]["promedio_dias"] == pytest.approx(200.0, abs=0.5)
    assert por_carrera["Doctorado"]["total_graduados"] == 0
    assert por_carrera["Doctorado"]["promedio_dias"] is None


def test_reporte_programado_conduccion_genera_archivo_envia_smtp_y_es_idempotente(
    entorno_panel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, session, _ = entorno_panel
    mensajes = []
    monkeypatch.setattr(settings, "storage_path", tmp_path / "storage")
    monkeypatch.setattr(reportes_programados, "enviar_mensaje_correo", mensajes.append)

    ahora = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    primero = ejecutar_reporte_programado_conduccion(session, ahora=ahora)
    assert primero["ejecutado"] is True
    assert primero["destinatarios"] == 2
    assert primero["archivo"] is not None

    ruta_archivo = settings.storage_path / primero["archivo"]
    assert ruta_archivo.exists()
    with ZipFile(ruta_archivo) as archivo:
        assert "xl/worksheets/sheet1.xml" in archivo.namelist()

    destinatarios = {msg["To"] for msg in mensajes}
    assert destinatarios == {"coordinador@example.com", "admin@example.com"}
    assert all(len(list(msg.iter_attachments())) == 1 for msg in mensajes)

    segundo = ejecutar_reporte_programado_conduccion(session, ahora=ahora)
    assert segundo["ejecutado"] is False
    assert segundo["motivo"] == "ya_enviado_en_periodo"
    assert len(mensajes) == 2

    forzado = ejecutar_reporte_programado_conduccion(session, ahora=ahora, forzar=True)
    assert forzado["ejecutado"] is True
    assert len(mensajes) == 4


def test_endpoints_reporte_programado_respetan_rbac_y_estado(
    entorno_panel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cliente, _, tokens = entorno_panel
    monkeypatch.setattr(settings, "storage_path", tmp_path / "storage")
    monkeypatch.setattr(reportes_programados, "enviar_mensaje_correo", lambda _msg: None)

    resp_cpr = cliente.post(
        "/api/v1/graduacion/reportes-programados/ejecutar",
        headers=_cabecera(tokens, "CPR"),
    )
    assert resp_cpr.status_code == 403

    resp_coord = cliente.post(
        "/api/v1/graduacion/reportes-programados/ejecutar",
        headers=_cabecera(tokens, "COORDINADOR"),
    )
    assert resp_coord.status_code == 200
    assert resp_coord.json()["ejecutado"] is True

    resp_estado = cliente.get(
        "/api/v1/graduacion/reportes-programados/estado",
        headers=_cabecera(tokens, "ADMIN"),
    )
    assert resp_estado.status_code == 200
    historial = resp_estado.json()
    assert len(historial) == 1
    assert historial[0]["destinatarios"] == 2
