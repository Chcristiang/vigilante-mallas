import argparse
import configparser
import json
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
import requests


def _parse_bool(valor: str, default: bool = False) -> bool:
    if not valor:
        return default
    return valor.strip().lower() in ("true", "1", "yes", "si", "sí")


def _parse_iso_dt(valor: str):
    if not valor:
        return None
    try:
        dt = datetime.fromisoformat(valor)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def cargar_config(ruta_ini: Path) -> dict:
    if not ruta_ini.exists():
        raise FileNotFoundError(f"No se encontró el archivo de configuración: {ruta_ini}")

    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ruta_ini, encoding="utf-8")

    if "API" not in parser:
        raise ValueError("Falta la sección [API] en config.ini")

    api = parser["API"]
    estado = parser["ESTADO"] if "ESTADO" in parser else {}
    correo = parser["CORREO"] if "CORREO" in parser else {}

    destinatarios_raw = correo.get("destinatarios", "")
    destinatarios = [d.strip() for d in destinatarios_raw.split(",") if d.strip()]

    return {
        "base_url": api.get("base_url", "").strip(),
        "cookie": api.get("cookie", "").strip(),
        "json_key": api.get("json_key", "object").strip(),
        "timeout": int(api.get("timeout", "20").strip() or "20"),
        "archivo_conocidas": Path(estado.get("archivo_conocidas", "mallas_conocidas.json").strip()),
        "archivo_nuevas": Path(estado.get("archivo_nuevas", "nuevas_mallas.txt").strip()),
        "enviar_correo": _parse_bool(correo.get("enviar_correo", "false"), default=False),
        "correo_sin_novedades": _parse_bool(correo.get("correo_sin_novedades", "false"), default=False),
        "smtp_server": correo.get("smtp_server", "smtp.gmail.com").strip(),
        "smtp_port": int(correo.get("smtp_port", "465").strip() or "465"),
        "remitente": correo.get("remitente", "").strip(),
        "app_password": correo.get("app_password", "").replace(" ", "").strip(),
        "destinatarios": destinatarios,
    }


def obtener_mallas_api(cfg: dict) -> dict:
    if not cfg["base_url"]:
        raise ValueError("El campo 'base_url' está vacío en [API].")

    headers = {
        "Accept": "application/json, text/plain, */*",
    }
    if cfg["cookie"]:
        headers["Cookie"] = cfg["cookie"]

    with requests.Session() as session:
        resp = session.get(cfg["base_url"], headers=headers, timeout=cfg["timeout"])
        resp.raise_for_status()

        try:
            payload = resp.json()
        except ValueError as exc:
            snippet = resp.text[:250].replace("\n", " ")
            raise RuntimeError(
                "La respuesta de la API no es un JSON válido (posible cookie vencida o redirección de login). "
                f"Inicio de respuesta: {snippet}"
            ) from exc

    clave = cfg["json_key"]
    if clave:
        if not isinstance(payload, dict) or clave not in payload:
            raise KeyError(f"No se encontró la clave '{clave}' en la respuesta JSON.")
        registros = payload[clave]
    else:
        registros = payload

    if not isinstance(registros, list):
        raise ValueError("Se esperaba una lista de mallas en la respuesta JSON.")

    mallas_actuales = {}
    for item in registros:
        if not isinstance(item, dict):
            continue
        malla_id = str(item.get("malla_id", "")).strip()
        if not malla_id:
            continue

        mallas_actuales[malla_id] = {
            "malla_id": malla_id,
            "malla_nombre": str(item.get("malla_nombre", "")).strip(),
            "banco_id": str(item.get("banco_id", "")).strip(),
            "banco_nombre": str(item.get("banco_nombre", "")).strip(),
        }

    return mallas_actuales


def cargar_conocidas(ruta: Path) -> dict:
    if not ruta.exists():
        return {}
    contenido = ruta.read_text(encoding="utf-8").strip()
    if not contenido:
        return {}
    data = json.loads(contenido)
    return data if isinstance(data, dict) else {}


def guardar_conocidas(ruta: Path, mallas: dict) -> None:
    ruta.write_text(
        json.dumps(mallas, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def formatear_resumen_mallas(mallas: list) -> str:
    lineas = []
    for m in mallas:
        extra = f" | Detectada: {m['detectada_local']}" if m.get("detectada_local") else ""
        lineas.append(
            f"- Malla: {m['malla_nombre']} | ID: {m['malla_id']} | "
            f"Banco: {m['banco_nombre']} (ID Banco: {m['banco_id']}){extra}"
        )
    return "\n".join(lineas)


def _enviar_mensaje_smtp(cfg: dict, asunto: str, cuerpo_texto: str, cuerpo_html: str) -> None:
    if not cfg["enviar_correo"]:
        print("Envío de correo desactivado en config.ini (enviar_correo = false).")
        return

    if not cfg["remitente"] or not cfg["app_password"] or not cfg["destinatarios"]:
        raise ValueError("Faltan datos de remitente, app_password o destinatarios en [CORREO].")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = asunto
    msg["From"] = cfg["remitente"]
    msg["To"] = ", ".join(cfg["destinatarios"])
    msg.attach(MIMEText(cuerpo_texto, "plain", "utf-8"))
    msg.attach(MIMEText(cuerpo_html, "html", "utf-8"))

    with smtplib.SMTP_SSL(cfg["smtp_server"], cfg["smtp_port"], timeout=20) as server:
        server.login(cfg["remitente"], cfg["app_password"])
        server.sendmail(cfg["remitente"], cfg["destinatarios"], msg.as_string())

    print(f"Correo enviado correctamente a: {', '.join(cfg['destinatarios'])}")


def enviar_alerta_correo(cfg: dict, nuevas: list) -> None:
    fecha_hora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    resumen_texto = formatear_resumen_mallas(nuevas)
    ids_espacio = " ".join(m["malla_id"] for m in nuevas)

    filas_html = "".join(
        f"""
        <tr>
            <td style="padding:8px;border:1px solid #ddd;"><b>{m['malla_nombre']}</b></td>
            <td style="padding:8px;border:1px solid #ddd;">{m['malla_id']}</td>
            <td style="padding:8px;border:1px solid #ddd;">{m['banco_nombre']}</td>
            <td style="padding:8px;border:1px solid #ddd;">{m['banco_id']}</td>
        </tr>
        """
        for m in nuevas
    )

    cuerpo_texto = (
        f"Se detectaron {len(nuevas)} malla(s) nueva(s) ({fecha_hora}):\n\n"
        f"{resumen_texto}\n\n"
        f"IDs separados por espacio:\n{ids_espacio}\n"
    )

    cuerpo_html = f"""
    <html>
    <body style="font-family: Arial, sans-serif; color: #222;">
        <h3 style="color: #004a99; margin-bottom: 6px;">Nuevas mallas detectadas ({len(nuevas)})</h3>
        <p style="margin-top: 0; color: #555; font-size: 13px;">Fecha de detección: {fecha_hora}</p>
        <table style="border-collapse: collapse; width: 100%; font-size: 14px; margin-bottom: 16px;">
            <thead>
                <tr style="background-color: #004a99; color: #fff; text-align: left;">
                    <th style="padding: 8px; border: 1px solid #ddd;">Malla Nombre</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Malla ID</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Banco Nombre</th>
                    <th style="padding: 8px; border: 1px solid #ddd;">Banco ID</th>
                </tr>
            </thead>
            <tbody>
                {filas_html}
            </tbody>
        </table>
        <p style="margin-bottom: 4px; font-size: 13px;"><b>IDs separados por espacio:</b></p>
        <pre style="background: #f4f6f8; padding: 10px; border: 1px solid #ccd4dc; border-radius: 4px;">{ids_espacio}</pre>
    </body>
    </html>
    """

    _enviar_mensaje_smtp(
        cfg=cfg,
        asunto=f"Nuevas mallas detectadas ({len(nuevas)})",
        cuerpo_texto=cuerpo_texto,
        cuerpo_html=cuerpo_html,
    )


def enviar_correo_sin_novedades(cfg: dict, total_monitoreadas: int) -> None:
    if not cfg["correo_sin_novedades"]:
        print("Correo de sin novedades desactivado (correo_sin_novedades = false).")
        return

    fecha_hora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    asunto = "Vigilante de mallas: no se encontraron nuevas mallas cargadas"

    cuerpo_texto = (
        f"Revisión completada ({fecha_hora}):\n"
        f"No se encontraron nuevas mallas cargadas.\n"
        f"Total de mallas monitoreadas: {total_monitoreadas}\n"
    )

    cuerpo_html = f"""
    <html>
    <body style="font-family: Arial, sans-serif; color: #222;">
        <h3 style="color: #2b547e; margin-bottom: 6px;">Sin nuevas mallas cargadas</h3>
        <p style="margin-top: 0; color: #555; font-size: 13px;">Fecha de revisión: {fecha_hora}</p>
        <p style="font-size: 14px;">
            Se realizó la revisión automática y <b>no se encontraron nuevas mallas cargadas</b>.
        </p>
        <p style="font-size: 13px; color: #444;">
            <b>Total de mallas monitoreadas:</b> {total_monitoreadas}
        </p>
    </body>
    </html>
    """

    _enviar_mensaje_smtp(
        cfg=cfg,
        asunto=asunto,
        cuerpo_texto=cuerpo_texto,
        cuerpo_html=cuerpo_html,
    )


def enviar_resumen_diario_24h(cfg: dict, mallas_24h: list, total_monitoreadas: int) -> None:
    fecha_hora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cantidad = len(mallas_24h)

    if cantidad > 0:
        asunto = f"Resumen diario (24h): {cantidad} malla(s) subida(s) hoy"
        resumen_texto = formatear_resumen_mallas(mallas_24h)
        ids_espacio = " ".join(m["malla_id"] for m in mallas_24h)

        filas_html = "".join(
            f"""
            <tr>
                <td style="padding:8px;border:1px solid #ddd;"><b>{m['malla_nombre']}</b></td>
                <td style="padding:8px;border:1px solid #ddd;">{m['malla_id']}</td>
                <td style="padding:8px;border:1px solid #ddd;">{m['banco_nombre']}</td>
                <td style="padding:8px;border:1px solid #ddd;">{m['banco_id']}</td>
                <td style="padding:8px;border:1px solid #ddd;">{m.get('detectada_local') or '-'}</td>
            </tr>
            """
            for m in mallas_24h
        )

        cuerpo_texto = (
            f"Resumen diario de mallas (últimas 24 horas) - Corte: {fecha_hora}\n"
            f"Total subidas en las últimas 24h: {cantidad}\n"
            f"Total de mallas monitoreadas: {total_monitoreadas}\n\n"
            f"{resumen_texto}\n\n"
            f"IDs separados por espacio:\n{ids_espacio}\n"
        )

        cuerpo_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #222;">
            <h3 style="color: #004a99; margin-bottom: 6px;">Resumen diario (últimas 24 horas): {cantidad} malla(s)</h3>
            <p style="margin-top: 0; color: #555; font-size: 13px;">Fecha de corte: {fecha_hora} | Total monitoreadas: {total_monitoreadas}</p>
            <table style="border-collapse: collapse; width: 100%; font-size: 14px; margin-bottom: 16px;">
                <thead>
                    <tr style="background-color: #004a99; color: #fff; text-align: left;">
                        <th style="padding: 8px; border: 1px solid #ddd;">Malla Nombre</th>
                        <th style="padding: 8px; border: 1px solid #ddd;">Malla ID</th>
                        <th style="padding: 8px; border: 1px solid #ddd;">Banco Nombre</th>
                        <th style="padding: 8px; border: 1px solid #ddd;">Banco ID</th>
                        <th style="padding: 8px; border: 1px solid #ddd;">Detectada</th>
                    </tr>
                </thead>
                <tbody>
                    {filas_html}
                </tbody>
            </table>
            <p style="margin-bottom: 4px; font-size: 13px;"><b>IDs separados por espacio:</b></p>
            <pre style="background: #f4f6f8; padding: 10px; border: 1px solid #ccd4dc; border-radius: 4px;">{ids_espacio}</pre>
        </body>
        </html>
        """
    else:
        asunto = "Resumen diario (24h): no se subieron mallas en las últimas 24 horas"
        cuerpo_texto = (
            f"Resumen diario de mallas (últimas 24 horas) - Corte: {fecha_hora}\n"
            f"No se subieron mallas durante todo el día (últimas 24 horas).\n"
            f"Total de mallas monitoreadas: {total_monitoreadas}\n"
        )
        cuerpo_html = f"""
        <html>
        <body style="font-family: Arial, sans-serif; color: #222;">
            <h3 style="color: #2b547e; margin-bottom: 6px;">Resumen diario (últimas 24 horas)</h3>
            <p style="margin-top: 0; color: #555; font-size: 13px;">Fecha de corte: {fecha_hora}</p>
            <p style="font-size: 14px;">
                Durante las últimas 24 horas <b>no se subieron nuevas mallas</b>.
            </p>
            <p style="font-size: 13px; color: #444;">
                <b>Total de mallas monitoreadas:</b> {total_monitoreadas}
            </p>
        </body>
        </html>
        """

    _enviar_mensaje_smtp(
        cfg=cfg,
        asunto=asunto,
        cuerpo_texto=cuerpo_texto,
        cuerpo_html=cuerpo_html,
    )


def obtener_mallas_ultimas_24h(mallas_conocidas: dict) -> list:
    limite = datetime.now(timezone.utc) - timedelta(hours=24)
    encontradas = []

    for malla_id, info in mallas_conocidas.items():
        if not isinstance(info, dict):
            continue
        dt_utc = _parse_iso_dt(str(info.get("detectada_en", "")).strip())
        if dt_utc and dt_utc >= limite:
            encontradas.append({
                "malla_id": str(info.get("malla_id", malla_id)).strip(),
                "malla_nombre": str(info.get("malla_nombre", "")).strip(),
                "banco_id": str(info.get("banco_id", "")).strip(),
                "banco_nombre": str(info.get("banco_nombre", "")).strip(),
                "detectada_local": dt_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "_dt_utc": dt_utc,
            })

    encontradas.sort(key=lambda x: x["_dt_utc"])
    for item in encontradas:
        item.pop("_dt_utc", None)
    return encontradas


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Vigilante de mallas nuevas")
    parser.add_argument(
        "--resumen-diario",
        action="store_true",
        help="Envía el resumen de mallas añadidas en las últimas 24 horas.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    base_dir = Path(__file__).resolve().parent
    ruta_ini = base_dir / "config.ini"

    cfg = cargar_config(ruta_ini)
    conocidas_path = base_dir / cfg["archivo_conocidas"]
    nuevas_path = base_dir / cfg["archivo_nuevas"]

    mallas_actuales = obtener_mallas_api(cfg)
    mallas_conocidas = cargar_conocidas(conocidas_path)
    ahora_iso = datetime.now(timezone.utc).isoformat()

    # Si el historial está vacío (primera ejecución), guardamos línea base sin disparar alerta masiva
    if not mallas_conocidas and mallas_actuales:
        base_con_fecha = {}
        for mid, info in mallas_actuales.items():
            base_con_fecha[mid] = {**info, "detectada_en": ahora_iso}
        guardar_conocidas(conocidas_path, base_con_fecha)
        if nuevas_path.exists():
            nuevas_path.unlink()
        print(
            f"Línea base inicial guardada con {len(base_con_fecha)} mallas en '{conocidas_path.name}'. "
            "A partir de la próxima ejecución se registrará la fecha de detección."
        )
        if args.resumen_diario:
            enviar_resumen_diario_24h(cfg, [], len(base_con_fecha))
        return 0

    ids_nuevos = sorted(set(mallas_actuales.keys()) - set(mallas_conocidas.keys()))
    nuevas_mallas = []

    if ids_nuevos:
        for mid in ids_nuevos:
            registro = {**mallas_actuales[mid], "detectada_en": ahora_iso}
            mallas_conocidas[mid] = registro
            nuevas_mallas.append(registro)

        resumen = formatear_resumen_mallas(nuevas_mallas)
        nuevas_path.write_text(resumen + "\n", encoding="utf-8")
        guardar_conocidas(conocidas_path, mallas_conocidas)

        print(f"Se detectaron {len(nuevas_mallas)} malla(s) nueva(s):")
        print(resumen)
        enviar_alerta_correo(cfg, nuevas_mallas)
    else:
        if nuevas_path.exists():
            nuevas_path.unlink()
        print(f"Sin novedades. Total mallas monitoreadas: {len(mallas_conocidas)}.")
        if not args.resumen_diario:
            enviar_correo_sin_novedades(cfg, len(mallas_conocidas))

    if args.resumen_diario:
        mallas_24h = obtener_mallas_ultimas_24h(mallas_conocidas)
        print(f"Resumen 24h: {len(mallas_24h)} malla(s) detectada(s) en las últimas 24 horas.")
        enviar_resumen_diario_24h(cfg, mallas_24h, len(mallas_conocidas))

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)