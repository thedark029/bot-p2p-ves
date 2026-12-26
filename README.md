# Bot de Alertas Binance P2P (USDT/VES vs BCV)

Monitorea cada 15 minutos el precio real de compra de USDT en Binance P2P (filtrado por tu monto en bolívares, tus bancos y comerciantes verificados), lo compara contra la tasa oficial del BCV y te avisa por Telegram cuando la **brecha porcentual** cae a zona barata.

## Qué incluye este proyecto

- `monitor.py` — Script principal (consulta Binance P2P + DolarApi BCV, guarda histórico en `data/historico_p2p.csv`, calcula percentil/Z-score de la brecha y envía alertas HTML a Telegram con link directo al anuncio).
- `.github/workflows/p2p_monitor.yml` — Automatización gratuita en GitHub Actions cada 15 minutos con guardado automático del histórico y control de *cooldown* (`data/state.json`).
- `requirements.txt` — Única dependencia: `requests`.
- `.env.example` — Plantilla para pruebas locales.

## Pasos para activarlo en GitHub (5 minutos)

### 1. Crear el bot de Telegram y obtener tu Chat ID
1. Abre **@BotFather** en Telegram, envía `/newbot`, elige un nombre y copia el **Token** (`TELEGRAM_BOT_TOKEN`).
2. Escríbele `/start` o cualquier mensaje a tu nuevo bot.
3. Obtén tu `TELEGRAM_CHAT_ID` escribiéndole a **@userinfobot** (o abriendo `https://api.telegram.org/bot<TU_TOKEN>/getUpdates` tras escribirle a tu bot).

### 2. Subir los archivos a un repositorio privado en GitHub
1. Crea un repositorio **privado** (ej. `bot-p2p-ves`).
2. Sube el contenido de esta carpeta respetando la ruta `.github/workflows/p2p_monitor.yml`.

### 3. Configurar los Secrets y Variables
En tu repositorio ve a **Settings → Secrets and variables → Actions**:

- En **Secrets** (obligatorios):
  - `TELEGRAM_BOT_TOKEN` — el token de @BotFather.
  - `TELEGRAM_CHAT_ID` — tu ID numérico de Telegram.

- En **Variables** (opcionales; si no las creas, usa los valores por defecto):
  - `MONTO_BS` — monto de referencia en bolívares (default: `10000`).
  - `PAY_TYPES` — bancos separados por coma (default: `PagoMovil,Banesco,Mercantil`).
  - `MAX_BRECHA_ABSOLUTA` — si quieres una alerta fija cuando la brecha vs BCV baje de cierto %, por ejemplo `12.0`.
  - `PERCENTIL_ALERTA` — dispara si la brecha está en el percentil más bajo (default: `15`).
  - `ZSCORE_ALERTA` — dispara si la brecha cae por debajo de este Z-score (default: `-1.5`).
  - `WINDOW_DAYS` — ventana de días para comparar la brecha (default: `7`).
  - `COOLDOWN_MINUTES` — espera mínima entre alertas repetidas (default: `180`).
  - `HEARTBEAT_HOURS` — cada cuántas horas enviar un resumen aunque no haya alerta (default: `24`, pon `0` para desactivar).

### 4. Probarlo al instante
Ve a la pestaña **Actions → Monitor Binance P2P USDT/VES → Run workflow**, deja marcado `force_report` en `true` y pulsa **Run workflow**. En unos 30 segundos recibirás el primer mensaje en Telegram con los precios en vivo y se creará `data/historico_p2p.csv`.

## Tip: verificar los nombres exactos de tus bancos

Si quieres comprobar cómo Binance llama exactamente a tu banco en VES, ejecuta localmente:

```bash
pip install -r requirements.txt
python monitor.py --list-pay-types
```

## Notas importantes

- **El histórico arranca desde cero:** con `MIN_SAMPLES_FOR_STATS=12` y ejecución cada 15 min, a partir de las ~3 horas ya empieza a calcular alertas estadísticas (y la ventana completa de 7 días se llena tras una semana).
- **No automatices compras ni transferencias bancarias:** el bot solo detecta la ventana de precio y te deja el enlace directo al anuncio para que tú ejecutes de forma segura.
- **GitHub Actions y el cron:** los cron gratuitos de GitHub pueden tener un retraso de algunos minutos según carga. Si algún día quieres ejecución puntual exacta, puedes disparar el workflow con `cron-job.org` o correr `monitor.py` en tu PC/VPS.
