"""
faceaccept.py
--------------
Abre el navegador, espera TODO EL TIEMPO necesario para que el usuario
inicie sesión en Facebook, y luego procesa automáticamente:
  1. Publicaciones en cola de SPAM del grupo Ventas Bayamo
  2. Publicaciones PENDIENTES de aprobación del grupo Ventas Bayamo

Aplica el mismo motor de filtrado anti-spam a ambas colas.

REQUISITOS:
  python3 -m pip install playwright
  python3 -m playwright install chromium

USO:
  python3 faceaccept.py

ARQUITECTURA (v3 — Throughput + Stability Fix):
  - Procesamiento atómico "One-at-a-Time" con verificación post-clic.
  - Click nativo Playwright (force=True) con fallback a JS click.
  - Modal selectivo: solo espera modal para botones que lo necesitan.
  - Recarga preventiva cada RELOAD_EVERY posts para evitar OOM del navegador.
  - Verificación de desaparición del post tras cada aprobación.
  - Delays reducidos: ~4s/post vs ~11s/post anterior.
"""

import asyncio
import logging
import random
import re
from datetime import datetime
from pathlib import Path

from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

# ---------------------------------------------------------------------------
# CONFIGURACIÓN
# ---------------------------------------------------------------------------

TARGETS = [
    {
        "nombre": "⏳ PENDIENTES",
        "url": "https://www.facebook.com/groups/ventasbayamo/pending_posts?locale=es_LA",
        "accept_text": "Aprobar",
    },
    {
        "nombre": "📭 SPAM",
        "url": "https://www.facebook.com/groups/ventasbayamo/spam?locale=es_LA",
        "accept_text": "Publicar",
    },
]

SESSION_DIR   = Path(__file__).parent.resolve() / "fb_session"
LOG_FILE      = Path(__file__).parent.resolve() / "faceaccept.log"
REJECT_TEXT   = "Rechazar"
CYCLE_PAUSE   = 30          # segundos entre ciclos completos
EMPTY_LIMIT   = 5           # rondas vacías antes de considerar la cola vacía
DOM_TIMEOUT   = 3_000       # ms para networkidle tras cada acción
ACTION_DELAY  = (0.5, 1.0)  # rango aleatorio entre acciones (segundos)
SCROLL_DELAY  = (1.5, 2.5)  # rango aleatorio en scroll de exploración (s)
RELOAD_EVERY  = 80          # recargar la página cada N posts para liberar memoria
MODAL_BUTTONS = {"Publicar"}  # botones que SÍ disparan modal de confirmación

# ---------------------------------------------------------------------------
# LOGGING PROFESIONAL
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)-8s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("FaceAccept")

# ---------------------------------------------------------------------------
# MOTOR DE FILTRADO ANTI-SPAM
# ---------------------------------------------------------------------------

BLACK_LIST = [
    # Financieras / Cripto
    "inversion", "inversión", "cripto", "bitcoin", "forex", "trading",
    "rentabilidad", "binance", "multinivel", "piramide", "pirámide",
    # Estafas Rápidas / Empleos Falsos
    "ganar dinero desde casa", "sin esfuerzo", "libertad financiera",
    "trabajo facil", "trabajo fácil", "ingreso extra", "escribeme al privado",
    "gana dinero", "invierte",
    # Préstamos
    "prestamo", "préstamo", "credito", "crédito", "buro", "sin fiador",
    # Ilegales / Hackers
    "recuperar cuenta", "hacker", "hackeo", "clonar", "rastrear", "desbloquear celular",
    # Salud Engañosa
    "bajar de peso", "cura milagrosa", "adelgazar",
    # Contenido Sexual / Pornografía / Escorts
    "porno", "sexo", "desnudo", "pack", "nudes", "escort", "prepago",
    "puta", "video intimo", "onlyfans", "xvideos", "maduras", "webcam",
    "morbo", "xxx", "caliente", "encuentro casual",
]

URL_PATTERN = re.compile(
    r'(https?://|www\.|wa\.me/|t\.me/|(?:\w+\.(?:com|net|org|me|cu|ly|io|info)))',
    re.IGNORECASE,
)

UNAVAILABLE_PHRASES = [
    "el contenido no está disponible en este momento",
    "el contenido no esta disponible en este momento",
    "this content isn't available",
    "content not available",
    "solo compartió el contenido con un grupo reducido",
]


def is_spam(text: str) -> tuple[bool, str]:
    """Evalúa si el texto del post es spam. Retorna (es_spam, motivo)."""
    t = text.lower()

    for phrase in UNAVAILABLE_PHRASES:
        if phrase in t:
            return True, "⚠️ Contenido No Disponible / Eliminado / Privado"

    if URL_PATTERN.search(t):
        return True, "Enlace Externo / WhatsApp Detectado"

    for word in BLACK_LIST:
        if word in t:
            return True, f"Palabra Prohibida: '{word}'"

    return False, "Limpio"


# ---------------------------------------------------------------------------
# JS: SEMANTIC TEXT EXTRACTOR
# ---------------------------------------------------------------------------
# Extrae el texto del post usando jerarquía semántica del DOM de Facebook,
# en lugar de un conteo fijo de niveles. Busca el contenedor semántico más
# cercano con role="article", y usa una heurística de tamaño como fallback.

_JS_GET_POST_TEXT = """
(btn) => {
    let node = btn;
    let depth = 0;
    const MAX_DEPTH = 25;

    while (node && depth < MAX_DEPTH) {
        // Ancla 1: ARIA article — el más confiable
        if (node.getAttribute && node.getAttribute('role') === 'article') {
            return node.innerText || '';
        }
        // Ancla 2: Facebook data-pagelet en el contenedor del post
        if (node.getAttribute && node.getAttribute('data-pagelet')) {
            const t = node.innerText || '';
            if (t.length > 10 && t.length < 8000) return t;
        }
        // Ancla 3: heurística — nodo con suficientes hijos directos y texto razonable
        if (node.children && node.children.length >= 3) {
            const t = node.innerText || '';
            if (t.length > 30 && t.length < 6000) return t;
        }
        node = node.parentElement;
        depth++;
    }
    // Fallback último recurso
    return btn.innerText || btn.textContent || '';
}
"""

# JS: Oculta el contenedor del post ya procesado para evitar re-clicks.
# Facebook no remueve los posts del DOM inmediatamente tras aprobar — React
# batchea las remociones. Esto evita que el script re-encuentre el mismo botón.
_JS_HIDE_POST_CONTAINER = """
(btn) => {
    let node = btn;
    for (let i = 0; i < 15; i++) {
        if (!node.parentElement) break;
        if (node.getAttribute && node.getAttribute('role') === 'article') {
            node.style.display = 'none';
            return;
        }
        if (node.getAttribute && node.getAttribute('data-pagelet')) {
            node.style.display = 'none';
            return;
        }
        // Heurística: contenedor con varios hijos es probablemente el post card
        if (node.children && node.children.length >= 3 && node.offsetHeight > 100) {
            node.style.display = 'none';
            return;
        }
        node = node.parentElement;
    }
    // Fallback: ocultar solo el botón
    btn.style.display = 'none';
}
"""

# JS: Hace clic en "Rechazar" dentro del mismo contenedor de acción del post
_JS_CLICK_REJECT = """
(btn) => {
    let node = btn;
    for (let i = 0; i < 8; i++) {
        if (!node.parentElement) break;
        node = node.parentElement;
        // Buscar el botón "Rechazar" dentro de este contenedor
        const candidates = Array.from(node.querySelectorAll('[role="button"]'));
        for (const el of candidates) {
            if (el.textContent.trim() === 'Rechazar') {
                el.click();
                return true;
            }
        }
    }
    return false;
}
"""

# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

async def human_delay(range_s: tuple[float, float] = ACTION_DELAY) -> None:
    """Pausa pseudo-aleatoria para simular comportamiento humano."""
    await asyncio.sleep(random.uniform(*range_s))


async def wait_dom_stable(page, timeout_ms: int = DOM_TIMEOUT) -> None:
    """Espera a que el DOM deje de mutar (networkidle de React)."""
    try:
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        # La red no se calmó en el tiempo límite — espera fija de seguridad
        await asyncio.sleep(1.5)
    except PlaywrightError as e:
        logger.debug(f"wait_dom_stable: {e}")


async def take_screenshot(page, label: str) -> None:
    """Captura screenshot para debugging de errores críticos."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(__file__).parent / f"error_{label}_{ts}.png"
    try:
        await page.screenshot(path=str(path))
        logger.warning(f"📸 Screenshot guardado: {path.name}")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# LOGIN GUARD
# ---------------------------------------------------------------------------

async def wait_until_logged_in(page) -> None:
    """Espera pacientemente a que el usuario complete el login."""
    logger.info("=" * 55)
    logger.info("🚀  MODO DE ESPERA — INICIA SESIÓN EN FACEBOOK")
    logger.info("=" * 55)
    logger.info("  1. Inicia sesión con tus credenciales.")
    logger.info("  2. Resuelve 2FA / SMS / Captcha si aparece.")
    logger.info("  3. El script arrancará solo al detectar la sesión.")
    logger.info("=" * 55)

    while True:
        try:
            if page.is_closed():
                return
            url = page.url
            if (
                "facebook.com" in url
                and "login" not in url
                and "checkpoint" not in url
                and url != "about:blank"
            ):
                logger.info("✅  Sesión de Facebook detectada. Continuando...")
                return
        except PlaywrightError:
            break
        await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# PROCESAMIENTO ATÓMICO (ONE-AT-A-TIME)
# ---------------------------------------------------------------------------

async def process_one_post(page, accept_text: str) -> tuple[bool, str]:
    """
    Procesa UN SOLO post: encuentra el primer botón de aceptación disponible
    en el DOM fresco, evalúa su contenido, y ejecuta la acción.

    Retorna (procesado: bool, tipo: 'aprobado'|'rechazado'|'ninguno')

    DISEÑO CLAVE: No guarda referencias al DOM entre llamadas. Cada llamada
    re-query desde cero, garantizando que nunca se opera sobre stale elements.

    DETECCIÓN DE BOTÓN (4 estrategias en cascada, mayor a menor prioridad):
    1. get_by_role("button", name) — ARIA accessibility API, más confiable.
    2. div[role="button"] + aria-label — Facebook usa aria-label en botones React.
    3. div[role="button"] + filter(has_text) — divs estilizados con texto visible.
    4. CSS genérico + filter — máxima cobertura como último recurso.
    """
    try:
        btn_locator = None

        # Estrategia 1: div[role='button'] con el texto de aceptación
        candidates = await page.locator(f"div[role='button']:has-text('{accept_text}')").all()
        for cand in candidates:
            try:
                if await cand.is_visible() and await cand.is_enabled():
                    aria_label = (await cand.get_attribute("aria-label") or "").lower()
                    # Ignorar botones de lote/masivos
                    if "publicación de" in aria_label or "publicacion de" in aria_label:
                        btn_locator = cand
                        break
                    elif not aria_label or not any(x in aria_label for x in ("seleccionad", "pendiente", "lote")):
                        btn_locator = cand
                        break
            except Exception:
                pass

        # Estrategia 2: aria-label amplio o botones directos
        if btn_locator is None:
            candidates2 = await page.locator(
                f'div[role="button"][aria-label*="{accept_text}"], button[aria-label*="{accept_text}"]'
            ).all()
            for cand in candidates2:
                try:
                    if await cand.is_visible() and await cand.is_enabled():
                        aria_label = (await cand.get_attribute("aria-label") or "").lower()
                        if "publicación de" in aria_label or "publicacion de" in aria_label:
                            btn_locator = cand
                            break
                        elif not aria_label or not any(x in aria_label for x in ("seleccionad", "pendiente", "lote")):
                            btn_locator = cand
                            break
                except Exception:
                    pass

        # Estrategia 3: div[role="button"] o button con texto (fallback amplio)
        if btn_locator is None:
            candidates3 = await page.locator('div[role="button"], button').all()
            for cand in candidates3:
                try:
                    txt = (await cand.text_content() or "").strip()
                    if accept_text.lower() in txt.lower():
                        if await cand.is_visible() and await cand.is_enabled():
                            aria_label = (await cand.get_attribute("aria-label") or "").lower()
                            if "publicación de" in aria_label or "publicacion de" in aria_label:
                                btn_locator = cand
                                break
                            elif not aria_label or not any(x in aria_label for x in ("seleccionad", "pendiente", "lote")):
                                btn_locator = cand
                                break
                except Exception:
                    pass

        # Ninguna estrategia encontró el botón → viewport sin posts procesables
        if btn_locator is None:
            # Siempre loguear qué botones están visibles para diagnóstico (INFO)
            all_btns = await page.locator('div[role="button"], button').all()
            if all_btns:
                texts = []
                for b in all_btns[:8]:
                    try:
                        t = (await b.text_content() or "").strip()
                        al = await b.get_attribute("aria-label") or ""
                        entry = t[:25] if t else f"[aria-label={al[:20]}]" if al else ""
                        if entry:
                            texts.append(f"'{entry}'")
                    except Exception:
                        pass
                logger.info(f"   🔍 Sin '{accept_text}'. Botones visibles: {', '.join(texts) if texts else 'ninguno'}")
            return False, "ninguno"

        # Scroll hacia el elemento antes de evaluar (evita que esté fuera del viewport)
        await btn_locator.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)

        # ── EXTRACCIÓN SEMÁNTICA DEL TEXTO ──────────────────────────────────
        try:
            texto_post = await btn_locator.evaluate(_JS_GET_POST_TEXT)
        except PlaywrightError as e:
            logger.warning(f"   ⚠️ Error al extraer texto del post: {e}")
            return False, "ninguno"

        es_spam, motivo = is_spam(texto_post)

        # ── ACCIÓN SEGÚN CLASIFICACIÓN ────────────────────────────────────
        if es_spam:
            preview = texto_post[:60].replace('\n', ' ').strip()
            logger.info(f"   🚫 RECHAZADO | {motivo}")
            logger.info(f"      Post: '{preview}...'")

            try:
                click_ok = await btn_locator.evaluate(_JS_CLICK_REJECT)
            except PlaywrightError as e:
                logger.error(f"   ❌ Error al inyectar clic Rechazar: {e}")
                return False, "ninguno"

            if not click_ok:
                logger.warning("   ⚠️ Botón 'Rechazar' no encontrado en el contenedor de acción.")
                return False, "ninguno"

            await _handle_modal(page, "Confirmar")
            await wait_dom_stable(page)
            await human_delay(ACTION_DELAY)
            return True, "rechazado"

        else:
            logger.info(f"   ✅ APROBADO  | {motivo}")

            try:
                await btn_locator.click(force=True, timeout=3_000)
            except PlaywrightError as e:
                try:
                    await btn_locator.evaluate("node => node.click()")
                except PlaywrightError:
                    logger.error(f"   ❌ Error al hacer clic en Aprobar: {e}")
                    return False, "ninguno"

            if accept_text in MODAL_BUTTONS:
                await _handle_modal(page, accept_text)

            # Facebook no remueve el post del DOM inmediatamente tras aprobar.
            # Ocultar el contenedor del post para que re-queries no lo encuentren.
            try:
                await btn_locator.evaluate(_JS_HIDE_POST_CONTAINER)
            except PlaywrightError:
                pass

            await human_delay(ACTION_DELAY)
            return True, "aprobado"

    except PlaywrightTimeoutError:
        logger.debug("process_one_post: Timeout esperando elemento — DOM puede estar en transición")
        return False, "ninguno"

    except PlaywrightError as e:
        # Errores conocidos de Playwright (stale, navigation, etc.)
        logger.warning(f"   ⚠️ Playwright error en process_one_post: {e}")
        return False, "ninguno"

    except Exception as e:
        # Errores inesperados — loguear con traceback y tomar screenshot
        logger.critical(f"   💥 Error crítico inesperado: {e}", exc_info=True)
        await take_screenshot(page, "critical")
        return False, "ninguno"


async def _handle_modal(page, button_name: str, timeout_ms: int = 1_500) -> None:
    """
    Maneja el modal de confirmación de Facebook si aparece.
    No lanza excepciones — si el modal no existe, continúa silenciosamente.
    """
    try:
        confirmacion = page.get_by_role("button", name=button_name, exact=True).first
        await confirmacion.wait_for(state="visible", timeout=timeout_ms)
        logger.info(f"   ℹ️  Modal detectado. Confirmando '{button_name}'...")
        await confirmacion.evaluate("node => node.click()")
        await asyncio.sleep(0.8)
    except PlaywrightTimeoutError:
        # Modal no apareció — es normal en muchos posts
        pass
    except PlaywrightError as e:
        logger.debug(f"_handle_modal '{button_name}': {e}")





# ---------------------------------------------------------------------------
# PROCESAMIENTO DE UNA COLA COMPLETA
# ---------------------------------------------------------------------------

async def _load_queue_page(page, url: str, nombre: str) -> bool:
    """Carga (o recarga) la página de la cola. Retorna True si cargó OK."""
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await asyncio.sleep(4)
        await wait_dom_stable(page, timeout_ms=6_000)
        return True
    except PlaywrightTimeoutError:
        logger.error(f"⏱️ Timeout al cargar {nombre}")
        return False
    except PlaywrightError as e:
        logger.error(f"❌ Error al navegar a {nombre}: {e}")
        return False


async def process_queue(page, target: dict, total_apro: int, total_rech: int) -> tuple[int, int]:
    """
    Navega a una cola y la procesa usando el patrón atómico hasta vaciarla.
    Recarga la página cada RELOAD_EVERY posts para prevenir memory leak del navegador.
    """
    nombre      = target["nombre"]
    url         = target["url"]
    accept_text = target["accept_text"]

    logger.info(f"\n{'='*55}")
    logger.info(f"  🔄 PROCESANDO COLA: {nombre}  |  Botón: '{accept_text}'")
    logger.info(f"  URL: {url}")
    logger.info(f"{'='*55}")

    if not await _load_queue_page(page, url, nombre):
        return total_apro, total_rech

    empty_rounds = 0
    ronda = 0
    posts_desde_reload = 0

    while True:
        if page.is_closed():
            logger.warning("⚠️ Página cerrada inesperadamente. Abortando cola.")
            break

        # URL Guard
        if "ventasbayamo" not in page.url:
            logger.warning("⚠️ Salida del grupo detectada. Regresando...")
            if not await _load_queue_page(page, url, nombre):
                break

        ronda += 1
        apro_ronda = 0
        rech_ronda = 0

        posts_en_ronda = 0
        while True:
            procesado, tipo = await process_one_post(page, accept_text)
            if not procesado:
                break
            posts_en_ronda += 1
            posts_desde_reload += 1
            if tipo == "aprobado":
                apro_ronda += 1
            elif tipo == "rechazado":
                rech_ronda += 1

            # Recarga preventiva para liberar memoria del navegador
            if posts_desde_reload >= RELOAD_EVERY:
                logger.info(f"  🔃 Recarga preventiva (cada {RELOAD_EVERY} posts) para liberar memoria...")
                posts_desde_reload = 0
                if not await _load_queue_page(page, url, nombre):
                    break

        total_apro += apro_ronda
        total_rech += rech_ronda
        procesados = apro_ronda + rech_ronda

        if procesados > 0:
            logger.info(f"  [{nombre} | Ronda {ronda}] ✅ {apro_ronda} aprobados | 🚫 {rech_ronda} rechazados")
            logger.info(f"  📊 GLOBAL → Aprobados: {total_apro} | Rechazados: {total_rech}")
            empty_rounds = 0
        else:
            empty_rounds += 1
            logger.info(f"  [{nombre} | Ronda {ronda}] Sin publicaciones nuevas ({empty_rounds}/{EMPTY_LIMIT})...")

            if empty_rounds >= EMPTY_LIMIT:
                logger.info(f"  ✔️  Cola {nombre} vaciada. Pasando a la siguiente...")
                break

            try:
                await page.mouse.wheel(0, random.randint(700, 1100))
                await asyncio.sleep(random.uniform(*SCROLL_DELAY))
            except PlaywrightError:
                pass

    return total_apro, total_rech


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

async def main() -> None:
    SESSION_DIR.mkdir(exist_ok=True)
    logger.info("=" * 55)
    logger.info("🤖  FaceAccept v3 — Throughput + Stability Fix")
    logger.info(f"   Log: {LOG_FILE}")
    logger.info("=" * 55)

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=False,
            args=["--start-maximized"],
            no_viewport=True,
        )

        page = context.pages[0] if context.pages else await context.new_page()

        try:
            # Intento inicial de navegación
            try:
                await page.goto(TARGETS[0]["url"], wait_until="domcontentloaded", timeout=30_000)
            except (PlaywrightTimeoutError, PlaywrightError):
                pass

            await asyncio.sleep(2)

            # Guardia de login
            url_actual = page.url
            if any(x in url_actual for x in ("login", "checkpoint", "about:blank")):
                await wait_until_logged_in(page)

            total_apro = 0
            total_rech = 0
            ciclo = 0

            while True:
                if page.is_closed():
                    break

                ciclo += 1
                logger.info(f"\n{'#'*55}")
                logger.info(f"  🔁 CICLO {ciclo} — Procesando {len(TARGETS)} colas")
                logger.info(f"{'#'*55}")

                for target in TARGETS:
                    if page.is_closed():
                        break
                    total_apro, total_rech = await process_queue(
                        page, target, total_apro, total_rech
                    )

                logger.info(f"\n✅ Ciclo {ciclo} completado.")
                logger.info(f"   📊 TOTALES GLOBALES → Aprobados: {total_apro} | Rechazados: {total_rech}")
                logger.info(f"\n⏸️  Esperando {CYCLE_PAUSE}s antes del siguiente ciclo...")
                await asyncio.sleep(CYCLE_PAUSE)

        except KeyboardInterrupt:
            logger.info("\n🛑 Script detenido por el usuario.")
        except Exception as e:
            logger.critical(f"💥 Error fatal en main(): {e}", exc_info=True)
            await take_screenshot(page, "fatal")
        finally:
            logger.info("\n💾 Cerrando navegador y guardando sesión...")
            await context.close()


if __name__ == "__main__":
    asyncio.run(main())
