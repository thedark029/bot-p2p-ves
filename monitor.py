import argparse
import csv
import html
import json
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from zoneinfo import ZoneInfo

    CARACAS_TZ = ZoneInfo("America/Caracas")
except Exception:
    CARACAS_TZ = timezone(timedelta(hours=-4))

BINANCE_P2P_URL = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
DOLARAPI_BCV_URL = "https://ve.dolarapi.com/v1/dolares/oficial"
BINANCE_AD_URL = "https://c2c.binance.com/en/adv?code={adv_no}"

DATA_DIR = Path("data")
CSV_PATH = DATA_DIR / "historico_p2p.csv"
STATE_PATH = DATA_DIR / "state.json"

CSV_FIELDS = [
    "timestamp_utc",
    "timestamp_vet",
    "bcv",
    "p2p_buy_mediana",
    "p2p_sell_mediana",
    "brecha_pct",
    "spread_p2p_pct",
    "monto_bs",
    "pay_types",
    "n_ads_buy",
    "mejor_anunciante",
    "mejor_adv_no",
]


def env_float(name: str, default: Optional[float]) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if raw == "":
        return default
    return float(raw)


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if raw == "":
        return default
    return int(raw)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "si", "sí", "on"}


def cargar_config() -> Dict[str, Any]:
    pay_types_raw = os.getenv("PAY_TYPES", "PagoMovil,Banesco,Mercantil").strip()
    pay_types = [p.strip() for p in pay_types_raw.split(",") if p.strip()]
    publisher_type = os.getenv("PUBLISHER_TYPE", "merchant").strip() or None

    return {
        "telegram_token": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        "monto_bs": env_int("MONTO_BS", 10000),
        "pay_types": pay_types,
        "publisher_type": publisher_type,
        "min_finish_rate": env_float("MIN_FINISH_RATE", 0.95) or 0.95,
        "min_month_orders": env_int("MIN_MONTH_ORDERS", 30),
        "top_n_ads": env_int("TOP_N_ADS", 5),
        "window_days": env_int("WINDOW_DAYS", 7),
        "min_samples": env_int("MIN_SAMPLES_FOR_STATS", 12),
        "percentil_alerta": env_float("PERCENTIL_ALERTA", 15.0) or 15.0,
        "zscore_alerta": env_float("ZSCORE_ALERTA", -1.5) or -1.5,
        "max_brecha_absoluta": env_float("MAX_BRECHA_ABSOLUTA", None),
        "cooldown_minutes": env_int("COOLDOWN_MINUTES", 180),
        "heartbeat_hours": env_int("HEARTBEAT_HOURS", 24),
        "retention_days": env_int("RETENTION_DAYS", 60),
        "dry_run": env_bool("DRY_RUN", False),
    }


def headers_binance() -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
    }


def consultar_p2p(
    trade_type: str,
    monto_bs: int,
    pay_types: List[str],
    publisher_type: Optional[str],
    min_finish_rate: float,
    min_month_orders: int,
    top_n_ads: int,
    rows: int = 20,
) -> Dict[str, Any]:
    """Consulta anuncios de Binance P2P para USDT/VES y devuelve estadísticas limpias."""
    payload: Dict[str, Any] = {
        "fiat": "VES",
        "page": 1,
        "rows": rows,
        "tradeType": trade_type,
        "asset": "USDT",
        "countries": [],
        "proMerchantAds": False,
        "shieldMerchantAds": False,
        "payTypes": pay_types,
        "transAmount": str(monto_bs) if monto_bs > 0 else "",
    }
    if publisher_type:
        payload["publisherType"] = publisher_type

    resp = requests.post(
        BINANCE_P2P_URL, json=payload, headers=headers_binance(), timeout=20
    )
    resp.raise_for_status()
    body = resp.json()
    data = body.get("data") or []

    filtrados = []
    for item in data:
        adv = item.get("adv") or {}
        advertiser = item.get("advertiser") or {}
        finish_rate = float(advertiser.get("monthFinishRate") or 0.0)
        order_count = int(advertiser.get("monthOrderCount") or 0)
        if finish_rate >= min_finish_rate and order_count >= min_month_orders:
            filtrados.append(
                {
                    "price": float(adv["price"]),
                    "adv_no": str(adv["advNo"]),
                    "min_bs": float(adv.get("minSingleTransAmount") or 0.0),
                    "max_bs": float(adv.get("maxSingleTransAmount") or 0.0),
                    "nick": str(advertiser.get("nickName") or "Comerciante"),
                    "finish_rate": finish_rate,
                    "order_count": order_count,
                    "pay_methods": [
                        m.get("identifier") or m.get("payType") or ""
                        for m in (adv.get("tradeMethods") or [])
                    ],
                }
            )

    if not filtrados:
        raise RuntimeError(
            f"No se encontraron anuncios válidos para {trade_type} "
            f"(monto={monto_bs} Bs., filtros={pay_types})."
        )

    filtrados.sort(key=lambda x: x["price"], reverse=(trade_type == "SELL"))
    top = filtrados[:top_n_ads]
    mediana = statistics.median([x["price"] for x in top])

    return {
        "mediana": round(mediana, 4),
        "n_ads": len(filtrados),
        "mejor": top[0],
        "top": top,
    }


def listar_pay_types(monto_bs: int) -> None:
    """Imprime los identificadores exactos de métodos de pago vistos en anuncios VES."""
    payload = {
        "fiat": "VES",
        "page": 1,
        "rows": 20,
        "tradeType": "BUY",
        "asset": "USDT",
        "countries": [],
        "proMerchantAds": False,
        "shieldMerchantAds": False,
        "payTypes": [],
        "transAmount": str(monto_bs) if monto_bs > 0 else "",
    }
    resp = requests.post(
        BINANCE_P2P_URL, json=payload, headers=headers_binance(), timeout=20
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []

    vistos: Dict[str, str] = {}
    for item in data:
        for m in (item.get("adv") or {}).get("tradeMethods") or []:
            ident = m.get("identifier") or m.get("payType") or ""
            nombre = m.get("tradeMethodName") or m.get("tradeMethodShortName") or ident
            if ident:
                vistos[ident] = nombre

    print("Métodos de pago detectados en Binance P2P (USDT/VES):")
    for ident, nombre in sorted(vistos.items()):
        print(f"  - {ident}  ({nombre})")


def consultar_bcv() -> Dict[str, Any]:
    """Obtiene la tasa oficial BCV desde DolarApi Venezuela."""
    resp = requests.get(DOLARAPI_BCV_URL, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    promedio = float(data["promedio"])
    if promedio <= 0:
        raise RuntimeError(f"Tasa BCV inválida recibida: {data}")
    return {
        "tasa": round(promedio, 4),
        "fecha_actualizacion": data.get("fechaActualizacion", ""),
    }


def leer_historico(retention_days: int) -> List[Dict[str, str]]:
    if not CSV_PATH.exists():
        return []
    limite = datetime.now(timezone.utc) - timedelta(days=retention_days)
    filas: List[Dict[str, str]] = []
    with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                ts = datetime.fromisoformat(row["timestamp_utc"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= limite:
                    filas.append(row)
            except Exception:
                continue
    return filas


def guardar_historico(filas: List[Dict[str, str]], nueva_fila: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    serializada = {k: str(nueva_fila.get(k, "")) for k in CSV_FIELDS}
    filas.append(serializada)
    with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(filas)


def cargar_estado() -> Dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar_estado(estado: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def calcular_estadisticas(
    filas: List[Dict[str, str]], brecha_actual: float, window_days: int
) -> Dict[str, Any]:
    limite = datetime.now(timezone.utc) - timedelta(days=window_days)
    valores: List[float] = []
    for row in filas:
        try:
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= limite:
                valores.append(float(row["brecha_pct"]))
        except Exception:
            continue

    n = len(valores)
    if n == 0:
        return {"n": 0, "media": None, "std": None, "zscore": None, "percentil": None}

    media = statistics.mean(valores)
    std = statistics.stdev(valores) if n >= 2 else 0.0
    zscore = (brecha_actual - media) / std if std > 1e-6 else 0.0
    menores_o_iguales = sum(1 for v in valores if v <= brecha_actual)
    percentil = (menores_o_iguales / n) * 100.0

    return {
        "n": n,
        "media": round(media, 2),
        "std": round(std, 2),
        "min": round(min(valores), 2),
        "max": round(max(valores), 2),
        "zscore": round(zscore, 2),
        "percentil": round(percentil, 1),
    }


def evaluar_alerta(
    brecha_actual: float, stats: Dict[str, Any], cfg: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    razones: List[str] = []

    umbral_abs = cfg["max_brecha_absoluta"]
    if umbral_abs is not None and brecha_actual <= umbral_abs:
        razones.append(f"Brecha ≤ umbral fijo ({umbral_abs:.2f}%)")

    if stats["n"] >= cfg["min_samples"]:
        if stats["percentil"] <= cfg["percentil_alerta"]:
            razones.append(
                f"Percentil {stats['percentil']:.1f}% ≤ {cfg['percentil_alerta']:.0f}% "
                f"(ventana {cfg['window_days']}d)"
            )
        if stats["zscore"] <= cfg["zscore_alerta"]:
            razones.append(
                f"Z-score {stats['zscore']:.2f} ≤ {cfg['zscore_alerta']:.2f} "
                f"(promedio {stats['media']:.2f}%)"
            )

    return bool(razones), razones


def en_cooldown(ultimo_iso: Optional[str], minutos: int) -> bool:
    if not ultimo_iso:
        return False
    try:
        ultimo = datetime.fromisoformat(ultimo_iso)
        if ultimo.tzinfo is None:
            ultimo = ultimo.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ultimo) < timedelta(minutes=minutos)
    except Exception:
        return False


def enviar_telegram(token: str, chat_id: str, mensaje_html: str) -> None:
    if not token or not chat_id:
        raise RuntimeError(
            "Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en las variables de entorno."
        )
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": mensaje_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def formatear_mensaje(
    titulo: str,
    razones: List[str],
    now_vet: datetime,
    bcv: float,
    buy: Dict[str, Any],
    sell: Dict[str, Any],
    brecha_pct: float,
    spread_pct: float,
    stats: Dict[str, Any],
    cfg: Dict[str, Any],
) -> str:
    mejor = buy["mejor"]
    link_ad = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos_txt = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"
    nick_esc = html.escape(mejor["nick"])
    metodos_ad = html.escape(", ".join(mejor["pay_methods"][:4]) or bancos_txt)

    lineas = [
        f"<b>{html.escape(titulo)}</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET",
        "",
        f"💵 <b>P2P Compra (mediana top {cfg['top_n_ads']}):</b> {buy['mediana']:,.2f} Bs.",
        f"🏛 <b>BCV oficial:</b> {bcv:,.2f} Bs.",
        f"📊 <b>Brecha vs BCV:</b> {brecha_pct:+.2f}%",
        f"↔️ <b>P2P Venta (mediana):</b> {sell['mediana']:,.2f} Bs. (spread {spread_pct:.2f}%)",
    ]

    if stats["n"] > 0:
        lineas.extend(
            [
                "",
                f"📈 <b>Referencia últimos {cfg['window_days']}d</b> ({stats['n']} muestras):",
                f"   • Promedio: {stats['media']:.2f}% | Rango: {stats['min']:.2f}% – {stats['max']:.2f}%",
                f"   • Percentil actual: {stats['percentil']:.1f}% | Z-score: {stats['zscore']:+.2f}",
            ]
        )

    if razones:
        lineas.append("")
        lineas.append("✅ <b>Motivo:</b> " + " · ".join(html.escape(r) for r in razones))

    lineas.extend(
        [
            "",
            f"🔎 <b>Mejor anuncio válido:</b> {mejor['price']:,.2f} Bs.",
            f"   • Comerciante: {nick_esc} ({mejor['finish_rate']*100:.1f}% / {mejor['order_count']} órd.)",
            f"   • Filtros: {cfg['monto_bs']:,} Bs. | {html.escape(bancos_txt)}",
            f"   • Métodos del anuncio: {metodos_ad}",
            f"🔗 <a href=\"{link_ad}\">Abrir anuncio en Binance P2P</a>",
        ]
    )

    return "\n".join(lineas)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor Binance P2P USDT/VES vs BCV con alertas a Telegram."
    )
    parser.add_argument(
        "--list-pay-types",
        action="store_true",
        help="Lista los códigos exactos de métodos de pago en Binance P2P (VES).",
    )
    parser.add_argument(
        "--force-report",
        action="store_true",
        help="Envía un reporte inmediato aunque no se dispare condición de compra.",
    )
    args = parser.parse_args()

    cfg = cargar_config()

    if args.list_pay_types:
        listar_pay_types(cfg["monto_bs"])
        return 0

    now_utc = datetime.now(timezone.utc)
    now_vet = now_utc.astimezone(CARACAS_TZ)

    bcv_info = consultar_bcv()
    bcv = bcv_info["tasa"]

    buy = consultar_p2p(
        trade_type="BUY",
        monto_bs=cfg["monto_bs"],
        pay_types=cfg["pay_types"],
        publisher_type=cfg["publisher_type"],
        min_finish_rate=cfg["min_finish_rate"],
        min_month_orders=cfg["min_month_orders"],
        top_n_ads=cfg["top_n_ads"],
    )
    sell = consultar_p2p(
        trade_type="SELL",
        monto_bs=cfg["monto_bs"],
        pay_types=cfg["pay_types"],
        publisher_type=cfg["publisher_type"],
        min_finish_rate=cfg["min_finish_rate"],
        min_month_orders=cfg["min_month_orders"],
        top_n_ads=cfg["top_n_ads"],
    )

    brecha_pct = round(((buy["mediana"] / bcv) - 1.0) * 100.0, 2)
    spread_pct = (
        round(((buy["mediana"] - sell["mediana"]) / sell["mediana"]) * 100.0, 2)
        if sell["mediana"] > 0
        else 0.0
    )

    filas = leer_historico(cfg["retention_days"])
    stats = calcular_estadisticas(filas, brecha_pct, cfg["window_days"])

    nueva_fila = {
        "timestamp_utc": now_utc.isoformat(),
        "timestamp_vet": now_vet.strftime("%Y-%m-%d %H:%M:%S"),
        "bcv": bcv,
        "p2p_buy_mediana": buy["mediana"],
        "p2p_sell_mediana": sell["mediana"],
        "brecha_pct": brecha_pct,
        "spread_p2p_pct": spread_pct,
        "monto_bs": cfg["monto_bs"],
        "pay_types": "|".join(cfg["pay_types"]),
        "n_ads_buy": buy["n_ads"],
        "mejor_anunciante": buy["mejor"]["nick"],
        "mejor_adv_no": buy["mejor"]["adv_no"],
    }
    guardar_historico(filas, nueva_fila)

    estado = cargar_estado()
    es_oportunidad, razones = evaluar_alerta(brecha_pct, stats, cfg)

    debe_enviar_alerta = es_oportunidad and not en_cooldown(
        estado.get("last_alert_utc"), cfg["cooldown_minutes"]
    )
    debe_enviar_heartbeat = (
        cfg["heartbeat_hours"] > 0
        and not en_cooldown(estado.get("last_heartbeat_utc"), cfg["heartbeat_hours"] * 60)
    )

    print(
        f"[{now_vet.strftime('%Y-%m-%d %H:%M VET')}] "
        f"BCV={bcv:.2f} | P2P_BUY={buy['mediana']:.2f} | P2P_SELL={sell['mediana']:.2f} | "
        f"Brecha={brecha_pct:+.2f}% | Muestras({cfg['window_days']}d)={stats['n']} | "
        f"Oportunidad={es_oportunidad}"
    )

    mensaje = None
    if debe_enviar_alerta:
        mensaje = formatear_mensaje(
            titulo="🟢 USDT/VES en zona barata (Binance P2P)",
            razones=razones,
            now_vet=now_vet,
            bcv=bcv,
            buy=buy,
            sell=sell,
            brecha_pct=brecha_pct,
            spread_pct=spread_pct,
            stats=stats,
            cfg=cfg,
        )
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], mensaje)
            estado["last_alert_utc"] = now_utc.isoformat()
            estado["last_heartbeat_utc"] = now_utc.isoformat()
    elif args.force_report or debe_enviar_heartbeat:
        titulo = (
            "📋 Reporte actual USDT/VES (Binance P2P)"
            if args.force_report
            else "📋 Resumen diario USDT/VES (Binance P2P)"
        )
        mensaje = formatear_mensaje(
            titulo=titulo,
            razones=[],
            now_vet=now_vet,
            bcv=bcv,
            buy=buy,
            sell=sell,
            brecha_pct=brecha_pct,
            spread_pct=spread_pct,
            stats=stats,
            cfg=cfg,
        )
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], mensaje)
            estado["last_heartbeat_utc"] = now_utc.isoformat()

    if mensaje and cfg["dry_run"]:
        print("\n--- DRY RUN (no enviado a Telegram) ---")
        print(mensaje)

    guardar_estado(estado)
    return 0


if __name__ == "__main__":
    sys.exit(main())
