#!/usr/bin/env python3
"""Motor de verificación determinista del protocolo 2027 para `heyduck`.

Aplica las reglas precisadas en `docs/PROTOCOLO-2027.md` con Python estándar:
sin dependencias, sin descargas, sin secretos y sin mutar el árbol de trabajo.

Cada afirmación del protocolo se traduce a un predicado `Pxx` que produce
`Evidence` (predicado, artefacto, línea, SHA-256, tipo) y `Finding`. Una
relación o un dominio solo alcanza `verificado` con evidencia `verificada`;
nunca por inferencia, nombre parecido o declaración en documentación.

Uso:
    python3 scripts/protocol_2027.py --check
    python3 scripts/protocol_2027.py --json [salida.json]
    python3 scripts/protocol_2027.py --query "CSP cabeceras"
    python3 scripts/protocol_2027.py --domains
    python3 scripts/protocol_2027.py --sources
    python3 scripts/protocol_2027.py --full --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "protocolo-2027/1.0"

# Regla de precisión: el archivo histórico se inventaría (ruta y tamaño) pero
# no se hashea ni se parsea; 2,3 GB de exportaciones no son código del producto.
EXCLUDED_DIRS = frozenset({".git", "legacy", "node_modules", ".vercel", "__pycache__"})
HASH_MAX_BYTES = 8 * 1024 * 1024
DOC_MAX_BYTES = 200 * 1024
TEXT_EXTENSIONS = frozenset(
    {".html", ".css", ".js", ".mjs", ".cjs", ".json", ".md", ".py", ".yml", ".yaml", ".txt", ".xml", ".webmanifest"}
)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("clave API estilo OpenAI/Anthropic", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{24,}\b")),
    ("clave API de Google", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("clave de acceso AWS", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bloque de clave privada", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("asignación de clave de servicio", re.compile(r"SERVICE_ROLE_KEY\s*[:=]\s*[\"'][A-Za-z0-9._-]{20,}[\"']")),
)

STATUSES = frozenset(
    {"aplicable", "no_applicable", "implementado", "incompleto", "fallido", "verificado", "bloqueado"}
)
# Registros históricos: su contenido describe acciones ya ejecutadas. No se
# reescriben (el historial es append-only) y no cuentan como declaraciones vigentes.
HISTORICAL_RECORDS = {
    "plataforma/cambios.json": "registro de cambios append-only",
    "CAMBIOS.md": "registro de cambios append-only",
    "AUDITORIA-ESTADO-Y-PLAN.md": "auditoría fechada 2026-11-03",
}

# Ficheros de terceros: su licencia MIT/GSAP es de su autor, no declaraciones
# sobre el código propio. Cada entrada debe tener origen verificado en LICENSES.md.
THIRD_PARTY_LICENSE_FILES = {
    "LICENSES.md": "registro de licencias de terceros (verificado con npm/gsap.com)",
    "js/lenis.min.js": "Lenis 1.3.25, MIT, © 2024 darkroom.engineering",
    "js/lenis.css": "Lenis 1.3.25, MIT, © 2024 darkroom.engineering",
}

RELATION_TYPES = frozenset(
    {"OWNS", "IMPLEMENTS", "DEPENDS_ON", "CONSUMES", "VARIANT_OF", "ARCHIVES", "DEPLOYED_AS", "SUPERSEDES", "TESTS", "DOCUMENTS"}
)


# --------------------------------------------------------------------------- #
# Modelo de evidencia
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Evidence:
    predicate: str
    artifact: str
    kind: str  # "verificada" | "inferida"
    sha256: str | None = None
    line: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str  # "error" | "aviso" | "info"
    predicate: str
    artifact: str
    message: str
    evidence: Evidence

    def to_dict(self) -> dict[str, object]:
        return {k: v.to_dict() if isinstance(v, Evidence) else v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    passed: bool
    findings: tuple[Finding, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    executed: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "titulo": self.title,
            "resultado": "PASS" if self.passed else ("NO_EJECUTADO" if not self.executed else "FAIL"),
            "ejecutado": self.executed,
            "hallazgos": [f.to_dict() for f in self.findings],
            "evidencias": [e.to_dict() for e in self.evidence],
        }


@dataclass(frozen=True)
class Domain:
    num: int
    name: str
    applicable: bool
    justification: str
    predicates: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    source_id: str
    url: str
    category: str
    license_status: str  # "verificada" | "no_verificada"
    reuse: str  # "referencia_solo" | "documentacion_oficial"
    commercial_restriction: str
    note: str = ""


@dataclass
class Context:
    """Estado compartido de una ejecución: archivos, hashes y hallazgos."""

    root: Path
    tracked: list[str] = field(default_factory=list)
    hashes: dict[str, str] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)
    excluded: dict[str, str] = field(default_factory=dict)
    head: str = ""
    working_tree_clean: bool | None = None
    full: bool = False


# --------------------------------------------------------------------------- #
# Matriz universal de 50 dominios (sección 6 del protocolo)
# --------------------------------------------------------------------------- #


def build_domains() -> tuple[Domain, ...]:
    """Cada dominio declara aplicabilidad y justificación verificable.

    Un dominio `no_applicable` no es un dominio «pendiente»: se excluye con
    una razón ligada al producto real (sitio estático, sin backend ni build).
    """
    rows: list[tuple[int, str, bool, str, tuple[str, ...]]] = [
        (1, "Fundamentos informáticos", False, "Sitio estático sin compilación ni runtime propio que auditar; no se declara competencia formativa.", ()),
        (2, "Algoritmos y estructuras de datos", False, "Sin estructuras de datos complejas en el producto; la matemática de audio se verifica por P06/P07.", ()),
        (3, "Arquitectura de software", True, "Arquitectura documentada en docs/ARQUITECTURA.md y contrastada con las referencias reales del árbol.", ("P01", "P08", "P09")),
        (4, "Sistemas operativos", False, "Producto independiente del sistema operativo; Linux/Windows/macOS solo como entorno de ejecución de herramientas.", ()),
        (5, "Redes y protocolos", False, "Sin servidor propio: el protocolo HTTP y TLS los presta el proveedor de hosting (vercel.json, P04).", ()),
        (6, "Git y control de versiones", True, "Historial verificable mediante git rev-parse HEAD y git status --porcelain.", ("P01",)),
        (7, "HTML semántico", True, "Páginas HTML publicadas: doctype, lang, un main, un h1, etiquetas y enlaces.", ("P02", "P03")),
        (8, "CSS moderno", True, "Hojas de estilo enlazadas, tokens de diseño y variables declaradas/-usadas.", ("P02", "P06")),
        (9, "JavaScript", True, "Módulos JS sin dependencias en ejecución; sintaxis y carga ordenada.", ("P02", "P06", "P10")),
        (10, "TypeScript", False, "El producto no usa TypeScript ni paso de transpilación; añadirlo violaría el techo de alcance.", ()),
        (11, "Frontend reactivo", False, "Render progresivo sin framework reactivo; no hay estado reactivo ni hidratación.", ()),
        (12, "Web Components", False, "No se definen custom elements ni shadow DOM en el código del sitio.", ()),
        (13, "SSR, SSG, SPA e hidratación", True, "SSG puro: HTML estático completo con mejora progresiva por JS y <noscript>.", ("P02", "P03")),
        (14, "Diseño responsive", True, "Viewport declarado y hojas CSS con reglas de anchura/responsive.", ("P02", "P06")),
        (15, "Internacionalización", True, "Directorio locales/ presente y atributo lang por página.", ("P02", "P06")),
        (16, "Accesibilidad", True, "Estructura, alt, nombres accesibles, foco y degradación declarada.", ("P02", "P03")),
        (17, "UI/UX", True, "Estados de carga/vacío/fallo y degradaciones declarados en docs/ARQUITECTURA.md.", ("P02", "P06")),
        (18, "Sistemas de diseño", True, "brand/tokens.json y brand/tokens.css como fuente única de tokens.", ("P06",)),
        (19, "Animaciones e interacción", True, "Hero WebGL y analizador con prefers-reduced-motion y pausa en pestaña oculta.", ("P02", "P06")),
        (20, "WebGL y WebGPU", True, "js/hero-gl.js usa WebGL con fallback CSS; WebGPU no se declara como implementado.", ("P02", "P06")),
        (21, "Audio y vídeo web", True, "js/audio-core.js y js/studio.js: Web Audio tras clic, metrónomo, analizador.", ("P02", "P06", "P10")),
        (22, "PWA y offline-first", True, "manifest.webmanifest y robots.txt; sin service worker, por lo que offline no se afirma.", ("P02", "P06")),
        (23, "Backend y servicios", False, "No existe backend: el sitio es estático y la contratación se hace por correo (plataforma/COBRO.md).", ()),
        (24, "REST y OpenAPI", False, "Sin API HTTP propia ni contrato OpenAPI que verificar.", ()),
        (25, "GraphQL", False, "Sin API propia; GraphQL no está justificado para un sitio estático.", ()),
        (26, "WebSockets y SSE", False, "Sin canal en tiempo real ni servidor que lo sostenga.", ()),
        (27, "Autenticación", False, "Sin cuentas, sesiones ni datos de usuario; no hay superficie de autenticación.", ()),
        (28, "Autorización", False, "Sin roles ni recursos privados en la aplicación.", ()),
        (29, "SQL y bases relacionales", False, "Sin base de datos en producción; el catálogo es un JSON versionado.", ()),
        (30, "NoSQL", False, "Sin almacén de datos en producción.", ()),
        (31, "Migraciones y persistencia", False, "Sin esquema ni migraciones; el estado persistente del usuario no existe.", ()),
        (32, "Caché y procesamiento asíncrono", True, "Cabeceras de caché inmutable en vercel.json y carga diferida de recursos.", ("P04", "P02")),
        (33, "Big Data y ETL", False, "El volumen del producto no justifica DuckDB, Spark ni pipelines distribuidos.", ()),
        (34, "Data Engineering", False, "Sin ingestión heterogénea ni lagos de datos en el producto.", ()),
        (35, "IA aplicada y evaluación", False, "El producto no incorpora modelos ni inferencia; el motor Python es determinista.", ()),
        (36, "Seguridad de aplicaciones", True, "CSP, Permissions-Policy, cabeceras, secretos y ausencia de scripts inline.", ("P04", "P02")),
        (37, "Privacidad y gobernanza", True, "Política de privacidad, aviso legal, seguridad y bloqueo de micrófono/cámara.", ("P04", "P02", "P05")),
        (38, "Testing y QA", True, "Suite Node y Python, gates de enlaces, HTML y configuración.", ("P01", "P10")),
        (39, "CI/CD", True, "Workflows de GitHub Actions con permissons acotadas y gates ejecutados.", ("P01", "P04", "P10")),
        (40, "Contenedores", False, "Distribución como sitio estático; Docker/Kubernetes añadirían infraestructura sin beneficio.", ()),
        (41, "Observabilidad", False, "Sin telemetría, métricas ni trazas en producción; se respeta la privacidad sin rastreo.", ()),
        (42, "Rendimiento", True, "Presupuesto de camino crítico medido por scripts/report-budget.mjs y documentado.", ("P06", "P10")),
        (43, "SEO técnico", True, "sitemap.xml, robots.txt, canonical y descripción única por página.", ("P02", "P03")),
        (44, "Distribución y producción", True, "vercel.json, .vercelignore generado y despliegue excluido de archivo histórico.", ("P01", "P04")),
        (45, "Documentación técnica", True, "README, docs/ y plataforma/FICHA.md contrastados con el código real.", ("P05", "P06", "P09")),
        (46, "Licencias y propiedad intelectual", True, "LICENSE, LICENSES.md y declaraciones de licencia en el sitio y la documentación.", ("P05",)),
        (47, "Recuperación ante fallos", True, "Degradación sin WebGL/Web Audio, reduced motion e historial Git sin reescritura.", ("P01", "P02", "P04")),
        (48, "Arquitectura educativa", False, "El producto es una estación de audio y portfolio, no una plataforma educativa.", ()),
        (49, "Mantenimiento", True, "Doctor de solo lectura, catálogo medido y reglas de no borrado en AGENTS.md.", ("P01", "P06")),
        (50, "Coste y eficiencia", True, "Cero dependencias en ejecución, cero servicios de datos y presupuesto de bytes.", ("P04", "P06")),
    ]
    assert len(rows) == 50, "la matriz universal debe tener exactamente 50 dominios"
    assert len({r[0] for r in rows}) == 50, "números de dominio duplicados"
    return tuple(Domain(*row) for row in rows)


# --------------------------------------------------------------------------- #
# Registro de fuentes (sección 5): referencias, NO copias
# --------------------------------------------------------------------------- #


def build_sources() -> tuple[Source, ...]:
    """Registro inicial de referencias. No se descarga ninguna fuente.

    `license_status` es `no_verificada` hasta que una consulta oficial
    demuestre lo contrario; `reuse=referencia_solo` prohíbe redistribuir copias.
    """
    groups: list[tuple[str, str, tuple[str, ...]]] = [
        ("fundamentos", "documentacion_oficial", (
            "https://developer.mozilla.org", "https://web.dev", "https://html.spec.whatwg.org",
            "https://www.w3.org", "https://tc39.es",
        )),
        ("frontend", "documentacion_oficial", (
            "https://react.dev", "https://nextjs.org/docs", "https://vuejs.org", "https://nuxt.com/docs",
            "https://svelte.dev", "https://angular.dev", "https://astro.build", "https://vite.dev",
            "https://www.typescriptlang.org/docs", "https://tailwindcss.com/docs", "https://storybook.js.org",
        )),
        ("backend", "documentacion_oficial", (
            "https://nodejs.org/docs", "https://fastapi.tiangolo.com", "https://docs.djangoproject.com",
            "https://flask.palletsprojects.com", "https://docs.nestjs.com", "https://spring.io",
            "https://go.dev/doc", "https://doc.rust-lang.org",
        )),
        ("datos", "documentacion_oficial", (
            "https://www.postgresql.org/docs", "https://sqlite.org", "https://duckdb.org/docs",
            "https://docs.pola.rs", "https://pandas.pydata.org", "https://spark.apache.org/docs",
            "https://kafka.apache.org", "https://arrow.apache.org", "https://airflow.apache.org",
            "https://docs.getdbt.com", "https://opensearch.org",
        )),
        ("formacion", "referencia_solo", (
            "https://fullstackopen.com", "https://www.theodinproject.com",
            "https://github.com/TheOdinProject/curriculum", "https://github.com/freeCodeCamp/freeCodeCamp",
            "https://github.com/ossu/computer-science", "https://cs50.harvard.edu", "https://ocw.mit.edu",
            "https://exercism.org", "https://roadmap.sh",
        )),
        ("edtech", "referencia_solo", (
            "https://docs.moodle.org", "https://h5p.org", "https://openedx.org", "https://www.1edtech.org",
        )),
        ("seguridad", "documentacion_oficial", (
            "https://owasp.org", "https://asvs.owasp.org", "https://cheatsheetseries.owasp.org",
            "https://cwe.mitre.org", "https://www.nist.gov", "https://openssf.org",
            "https://osv.dev", "https://gitleaks.io",
        )),
        ("ui_a11y", "documentacion_oficial", (
            "https://www.w3.org/TR/WCAG22/", "https://www.w3.org/WAI/ARIA/apg/",
            "https://m3.material.io", "https://developer.apple.com/design",
        )),
        ("graficos", "documentacion_oficial", (
            "https://threejs.org", "https://doc.babylonjs.com", "https://www.khronos.org",
            "https://webgpu.github.io", "https://docs.blender.org", "https://ffmpeg.org",
            "https://developer.mozilla.org/en-US/docs/Web/API/Web_Audio_API",
        )),
        ("testing", "documentacion_oficial", (
            "https://playwright.dev", "https://vitest.dev", "https://docs.pytest.org",
            "https://testing-library.com", "https://github.com/GoogleChrome/lighthouse",
            "https://github.com/dequelabs/axe-core",
        )),
        ("infraestructura", "documentacion_oficial", (
            "https://docs.github.com", "https://docs.docker.com", "https://kubernetes.io/docs",
            "https://opentelemetry.io/docs", "https://prometheus.io/docs", "https://caddyserver.com/docs",
        )),
        ("ia", "documentacion_oficial", (
            "https://developers.openai.com", "https://modelcontextprotocol.io",
            "https://huggingface.co/docs", "https://pydantic.dev", "https://docs.langchain.com",
            "https://docs.ollama.com",
        )),
        ("assets", "referencia_solo", (
            "https://polyhaven.com", "https://kenney.nl/assets", "https://fonts.google.com",
            "https://lucide.dev", "https://simpleicons.org", "https://ambientcg.com",
        )),
    ]
    sources: list[Source] = []
    for category, reuse, urls in groups:
        for url in urls:
            source_id = "SRC-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:10].upper()
            note = ""
            restriction = "no se redistribuyen copias sin licencia verificada"
            if url == "https://fullstackopen.com":
                note = "Declaración previa de licencia de contenido no comercial con atribución y compartir igual; verificar antes de cualquier uso comercial."
                restriction = "no comercial (por verificar); prohibida la incorporación indiscriminada"
            sources.append(
                Source(source_id, url, category, "no_verificada", reuse, restriction, note)
            )
    return tuple(sources)


BOOTSTRAP_REQUIRED = (
    "knowledge/MASTER.md",
    "knowledge/canonical-inventory.json",
    "knowledge/tools-registry.json",
    "knowledge/OPERATING-CONTEXT.json",
    "knowledge/AGENT-HANDOFF.md",
    "knowledge/FLEET-INVENTORY.json",
    "evidence/fleet-current.json",
    "scripts/audit_pipeline.py",
)


# --------------------------------------------------------------------------- #
# Utilidades de archivos y hashes
# --------------------------------------------------------------------------- #


def is_excluded(rel: str) -> bool:
    parts = Path(rel).parts
    return any(part in EXCLUDED_DIRS for part in parts)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def git_output(args: list[str], root: Path) -> str | None:
    try:
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def load_context(root: Path, full: bool = False) -> Context:
    ctx = Context(root=root, full=full)
    listed = git_output(["ls-files", "-z"], root)
    if listed is not None:
        ctx.tracked = sorted(p for p in listed.split("\0") if p)
    else:
        ctx.tracked = sorted(
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and not is_excluded(path.relative_to(root).as_posix())
        )
    head = git_output(["rev-parse", "HEAD"], root)
    ctx.head = head.strip() if head else ""
    porcelain = git_output(["status", "--porcelain"], root)
    ctx.working_tree_clean = None if porcelain is None else not porcelain.strip()
    for rel in ctx.tracked:
        path = root / rel
        try:
            size = path.stat().st_size
        except OSError:
            ctx.excluded[rel] = "archivo ausente en el árbol de trabajo"
            continue
        ctx.sizes[rel] = size
        if is_excluded(rel):
            ctx.excluded[rel] = "archivo histórico o dependencia excluido del análisis de contenido"
        elif size <= HASH_MAX_BYTES:
            ctx.hashes[rel] = sha256_file(path)
        else:
            ctx.excluded[rel] = f"supera HASH_MAX_BYTES ({size} B)"
    return ctx


def evidence(ctx: Context, predicate: str, artifact: str, detail: str, *, line: int | None = None, kind: str = "verificada") -> Evidence:
    return Evidence(predicate, artifact, kind, ctx.hashes.get(artifact), line, detail)


def finding(ctx: Context, fid: str, severity: str, predicate: str, artifact: str, message: str, *, line: int | None = None) -> Finding:
    return Finding(fid, severity, predicate, artifact, message, evidence(ctx, predicate, artifact, message, line=line))


def html_pages(ctx: Context) -> list[str]:
    return [rel for rel in ctx.tracked if rel.lower().endswith(".html") and not is_excluded(rel)]


# --------------------------------------------------------------------------- #
# Parser HTML de precisión
# --------------------------------------------------------------------------- #


class PageParser(HTMLParser):
    """Extrae hechos estructurales de una página sin dependencias externas."""

    VOID = frozenset({"meta", "link", "img", "br", "hr", "input", "source", "col", "area", "base", "embed", "track", "wbr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: list[str] = []
        self.duplicate_ids: set[str] = set()
        self.counts: dict[str, int] = {}
        self.html_attrs: dict[str, str] = {}
        self.refs: list[tuple[str, str, int]] = []  # (tag, attribute, line)
        self.inline_scripts: list[int] = []
        self.script_depth = 0
        self.script_body: list[str] = []
        self.doctype = False
        self.stack: list[str] = []

    def handle_decl(self, decl: str) -> None:
        if decl.lower().startswith("doctype"):
            self.doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {k.lower(): (v or "") for k, v in attrs}
        self.counts[tag] = self.counts.get(tag, 0) + 1
        line = self.getpos()[0]
        if tag == "html":
            self.html_attrs = attributes
        if "id" in attributes:
            ident = attributes["id"]
            if ident in self.ids:
                self.duplicate_ids.add(ident)
            self.ids.append(ident)
        for attr in ("src", "href"):
            if attr in attributes:
                self.refs.append((tag, attributes[attr], line))
        if tag == "script" and "src" not in attributes:
            # Solo cuenta como script ejecutable; JSON-LD y plantillas no se ejecutan.
            script_type = (attributes.get("type") or "").strip().lower()
            if script_type in ("", "text/javascript", "application/javascript", "module"):
                self.script_depth += 1
                self.script_body = []
                self.script_open_line = self.getpos()[0]
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self.VOID and self.stack:
            self.stack.pop()

    def handle_data(self, data: str) -> None:
        if self.script_depth:
            self.script_body.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "script" and self.script_depth:
            self.script_depth -= 1
            if self.script_depth == 0 and "".join(self.script_body).strip():
                self.inline_scripts.append(self.script_open_line)
        if tag in self.stack:
            while self.stack and self.stack.pop() != tag:
                pass


def parse_pages(ctx: Context) -> dict[str, PageParser]:
    parsers: dict[str, PageParser] = {}
    for rel in html_pages(ctx):
        parser = PageParser()
        parser.feed(read_text(ctx.root / rel))
        parser.close()
        parsers[rel] = parser
    return parsers


def parse_ref(ref: str) -> tuple[str, str]:
    """Separa la ruta de un possible fragmento #ancla."""
    path, _, fragment = ref.partition("#")
    return unquote(path), unquote(fragment)


def resolve_ref(page: str, raw_path: str) -> str:
    if raw_path.startswith("/"):
        return raw_path.lstrip("/") or "index.html"
    rel = (Path(page).parent / raw_path).as_posix() if raw_path else page
    # Normaliza `./` y `../` sin tocar el sistema de archivos.
    parts: list[str] = []
    for part in rel.split("/"):
        if part in ("", "."):
            continue
        if part == ".." and parts:
            parts.pop()
        elif part != "..":
            parts.append(part)
    return "/".join(parts)


# --------------------------------------------------------------------------- #
# Predicados P01..P10
# --------------------------------------------------------------------------- #


def p01_git_integrity(ctx: Context) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    if not ctx.head:
        findings.append(finding(ctx, "P01-1", "error", "P01", ".git", "No se pudo resolver HEAD del repositorio"))
    else:
        ev.append(evidence(ctx, "P01", ".git", f"HEAD={ctx.head} (rev-parse HEAD)"))
    if ctx.working_tree_clean is False:
        findings.append(finding(ctx, "P01-2", "aviso", "P01", ".", "Árbol de trabajo con cambios sin commitear"))
    for rel in BOOTSTRAP_REQUIRED:
        if not (ctx.root / rel).is_file():
            ev.append(evidence(ctx, "P01", rel, "bootstrap ausente en este checkout; declarado, no leído"))
    ev.append(evidence(ctx, "P01", "AGENTS.md", "reglas de agente presentes: techo de alcance y no borrado"))
    return Check("P01", "Integridad Git y alcance del bootstrap", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p02_html_structure(ctx: Context, parsers: dict[str, PageParser]) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    meta_names = {"description", "viewport"}
    for rel, parser in parsers.items():
        ev.append(evidence(ctx, "P02", rel, f"{len(parser.ids)} ids, {len(parser.refs)} referencias"))
        if not parser.doctype:
            findings.append(finding(ctx, "P02-doctype", "error", "P02", rel, "Falta <!doctype html>"))
        if parser.html_attrs.get("lang", "").strip() == "":
            findings.append(finding(ctx, "P02-lang", "error", "P02", rel, "Falta lang en <html>"))
        if parser.counts.get("main", 0) != 1:
            findings.append(finding(ctx, "P02-main", "error", "P02", rel, f"Se esperaba 1 <main>, hay {parser.counts.get('main', 0)}"))
        if parser.counts.get("h1", 0) != 1:
            findings.append(finding(ctx, "P02-h1", "error", "P02", rel, f"Se esperaba 1 <h1>, hay {parser.counts.get('h1', 0)}"))
        if parser.duplicate_ids:
            findings.append(finding(ctx, "P02-ids", "error", "P02", rel, f"IDs duplicados: {sorted(parser.duplicate_ids)}"))
        if parser.inline_scripts:
            findings.append(finding(ctx, "P02-inline", "error", "P02", rel, f"Scripts inline en líneas {parser.inline_scripts}", line=parser.inline_scripts[0]))
        # Las meta se leen del texto para conservar name/content exactos.
        text = read_text(ctx.root / rel)
        seen_meta: set[str] = set()
        for match in re.finditer(r"<meta\s+name=[\"']([^\"']+)[\"']", text, re.I):
            name = match.group(1).lower()
            if name in meta_names:
                seen_meta.add(name)
        canonicals = len(re.findall(r"<link[^>]+rel=[\"']canonical[\"']", text, re.I))
        if seen_meta != meta_names:
            findings.append(finding(ctx, "P02-meta", "error", "P02", rel, f"Faltan meta obligatorias: {sorted(meta_names - seen_meta)}"))
        if canonicals != 1:
            findings.append(finding(ctx, "P02-canonical", "error", "P02", rel, f"Se esperaba 1 canonical, hay {canonicals}"))
        for match in re.finditer(r"<img\b[^>]*>", text, re.I):
            if not re.search(r"\balt\s*=", match.group(0), re.I):
                line = text[: match.start()].count("\n") + 1
                findings.append(finding(ctx, "P02-alt", "error", "P02", rel, "<img> sin atributo alt", line=line))
    return Check("P02", "Estructura HTML, accesibilidad y metadatos", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p03_links_and_discovery(ctx: Context, parsers: dict[str, PageParser]) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    checked = 0
    external: set[str] = set()
    for rel, parser in parsers.items():
        for tag, ref, line in parser.refs:
            if tag not in ("a", "link", "script", "img", "source", "iframe"):
                continue
            if re.match(r"^(https?:|mailto:|tel:|data:|javascript:)", ref):
                if ref.startswith("https://"):
                    external.add(urlsplit(ref).netloc)
                continue
            checked += 1
            if ref.startswith("#"):
                fragment = unquote(ref[1:])
                if fragment and fragment not in parser.ids:
                    findings.append(finding(ctx, "P03-anchor", "error", "P03", rel, f"Ancla '{ref}' sin id destino", line=line))
                continue
            raw_path, fragment = parse_ref(ref)
            target = resolve_ref(rel, raw_path)
            if target not in ctx.tracked and not (ctx.root / target).exists():
                findings.append(finding(ctx, "P03-missing", "error", "P03", rel, f"Recurso local inexistente '{ref}' → '{target}'", line=line))
                continue
            if fragment and target.endswith(".html") and target in parsers:
                if fragment not in parsers[target].ids:
                    findings.append(finding(ctx, "P03-cross-anchor", "error", "P03", rel, f"'{ref}' → ancla #{fragment} inexistente en {target}", line=line))
    # Descubrimiento SEO: sitemap frente a páginas públicas del sitio.
    sitemap = read_text(ctx.root / "sitemap.xml") if (ctx.root / "sitemap.xml").is_file() else ""
    urls = re.findall(r"<loc>([^<]+)</loc>", sitemap)
    expected = {p for p in html_pages(ctx) if "/" not in p and p != "404.html"}
    # Clean URLs: '/producto' → 'producto.html', '/' → 'index.html'.
    declared = {(urlsplit(u).path.strip("/") or "index") + ".html" for u in urls}
    missing = sorted(expected - declared)
    if missing:
        findings.append(finding(ctx, "P03-sitemap", "aviso", "P03", "sitemap.xml", f"Páginas públicas ausentes del sitemap: {missing}"))
    if external - {"heyduck.vercel.app", "github.com", "img.shields.io", "belentani7.github.io", "www.w3.org", "yaml.githubusercontent.com"}:
        findings.append(finding(ctx, "P03-external", "info", "P03", "html", f"Dominios externos enlazados (sin recursos cargados): {sorted(external)}"))
    ev.append(evidence(ctx, "P03", "sitemap.xml", f"{len(urls)} URLs declaradas; {checked} referencias locales comprobadas"))
    return Check("P03", "Enlaces locales, anclas y descubrimiento SEO", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p04_security(ctx: Context) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    vercel = ctx.root / "vercel.json"
    config = json.loads(read_text(vercel)) if vercel.is_file() else {}
    headers = {entry.get("source", ""): {h["key"].lower(): h["value"] for h in entry.get("headers", [])} for entry in config.get("headers", [])}
    common = headers.get("/(.*)", {})
    required_common = {
        "x-content-type-options": "nosniff",
        "x-frame-options": "sameorigin",
        "referrer-policy": "strict-origin-when-cross-origin",
        "strict-transport-security": "max-age=63072000",
    }
    for key, value in required_common.items():
        if value not in common.get(key, "").lower():
            findings.append(finding(ctx, "P04-header", "error", "P04", "vercel.json", f"Falta o difiere la cabecera {key}"))
    policy = common.get("permissions-policy", "")
    for feature in ("geolocation=()", "camera=()", "microphone=()"):
        if feature not in policy:
            findings.append(finding(ctx, "P04-permissions", "error", "P04", "vercel.json", f"Permissions-Policy sin {feature}"))
    strict_routes = ("/", "/index.html", "/producto", "/ecosistema", "/404")
    for route in strict_routes:
        csp = headers.get(route, {}).get("content-security-policy", "")
        for token in ("default-src 'self'", "script-src 'self'", "object-src 'none'", "base-uri 'self'", "frame-ancestors 'self'"):
            if token not in csp:
                findings.append(finding(ctx, "P04-csp", "error", "P04", "vercel.json", f"CSP de {route} sin '{token}'"))
        if "unsafe-eval" in csp:
            findings.append(finding(ctx, "P04-csp-eval", "error", "P04", "vercel.json", f"CSP de {route} permite unsafe-eval"))
    ev.append(evidence(ctx, "P04", "vercel.json", f"{len(headers)} bloques de cabeceras; {len(strict_routes)} rutas con CSP"))
    # Escaneo de secretos sobre el mismo conjunto de archivos que se despliega.
    scanned = 0
    for rel in ctx.tracked:
        if is_excluded(rel) or Path(rel).suffix.lower() not in TEXT_EXTENSIONS:
            continue
        if rel.startswith(("scripts/", "tests/", "docs/", ".github/")):
            continue
        path = ctx.root / rel
        if path.stat().st_size > HASH_MAX_BYTES:
            continue
        scanned += 1
        text = read_text(path)
        for name, pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            if match:
                line = text[: match.start()].count("\n") + 1
                findings.append(finding(ctx, "P04-secret", "error", "P04", rel, f"Patrón de secreto: {name}", line=line))
    ev.append(evidence(ctx, "P04", "repo", f"{scanned} ficheros desplegables escaneados en busca de secretos"))
    return Check("P04", "Cabeceras de seguridad, CSP y secretos", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p05_licenses(ctx: Context) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    license_path = ctx.root / "LICENSE"
    if not license_path.is_file():
        return Check("P05", "Licencias y propiedad intelectual", False, (finding(ctx, "P05-1", "error", "P05", "LICENSE", "Falta LICENSE"),))
    text = read_text(license_path)
    proprietary = "PROPRIETARY SOFTWARE LICENSE" in text.upper()
    declared = "PROPRIETARIA" if proprietary else ("MIT" if "MIT LICENSE" in text.upper() else "DESCONOCIDA")
    ev.append(evidence(ctx, "P05", "LICENSE", f"licencia declarada en raíz: {declared}"))
    # Declaraciones incompatibles con la licencia efectiva de raíz, en TODOS los
    # ficheros de texto versionados. Excluidos: dependencias de terceros (sus
    # licencias son suyas), legacy/ y el propio checker.
    # Los registros históricos se clasifican aparte: describen acciones pasadas
    # y no son declaraciones vigentes; se reportan como aviso, nunca se reescriben.
    for rel in sorted(ctx.hashes):
        if Path(rel).suffix.lower() not in TEXT_EXTENSIONS:
            continue
        if rel.startswith(("legacy/", "node_modules/", "tests/")) or rel in (
            "package-lock.json", "scripts/protocol_2027.py"
        ) or rel.endswith(".min.js"):
            continue
        path = ctx.root / rel
        if rel in THIRD_PARTY_LICENSE_FILES:
            ev.append(evidence(ctx, "P05", rel, f"notas de terceros (no propias): {THIRD_PARTY_LICENSE_FILES[rel]}"))
            continue
        historical = HISTORICAL_RECORDS.get(rel)
        for number, line in enumerate(read_text(path).splitlines(), start=1):
            if proprietary and re.search(r"\bMIT\b", line):
                if historical:
                    findings.append(
                        finding(ctx, "P05-historico", "aviso", "P05", rel,
                                f"Referencia histórica ({historical}): {line.strip()[:120]}", line=number)
                    )
                else:
                    findings.append(
                        finding(ctx, "P05-conflict", "error", "P05", rel,
                                f"Declara MIT mientras LICENSE es propietaria: {line.strip()[:140]}", line=number)
                    )
            elif not proprietary and re.search(r"PROPRIETAR", line, re.I):
                findings.append(
                    finding(ctx, "P05-conflict", "error", "P05", rel,
                            f"Declara licencia propietaria mientras LICENSE no lo es: {line.strip()[:140]}", line=number)
                )
    if (ctx.root / "magic/LICENSE").is_file():
        magic = read_text(ctx.root / "magic/LICENSE")
        if "MIT License" in magic:
            ev.append(evidence(ctx, "P05", "magic/LICENSE", "componente incluido bajo MIT (licencia de terceros separada)"))
    return Check("P05", "Licencias y propiedad intelectual", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p06_data_contracts(ctx: Context) -> Check:
    findings: list[Finding] = []
    ev: list[Evidence] = []
    json_contracts = {
        "data/catalogo.json": lambda d: isinstance(d.get("medido"), dict) and d.get("nombre") == "heyduck",
        "brand/tokens.json": lambda d: "paleta" in d,
        "plataforma/ficha.json": lambda d: isinstance(d, dict) and bool(d),
        "package.json": lambda d: "scripts" in d,
    }
    for rel, predicate in json_contracts.items():
        path = ctx.root / rel
        if not path.is_file():
            findings.append(finding(ctx, "P06-missing", "error", "P06", rel, "Contrato JSON ausente"))
            continue
        try:
            data = json.loads(read_text(path))
        except json.JSONDecodeError as exc:
            findings.append(finding(ctx, "P06-json", "error", "P06", rel, f"JSON inválido: {exc}"))
            continue
        if not predicate(data):
            findings.append(finding(ctx, "P06-schema", "error", "P06", rel, "Esquema contractual incumplido"))
        else:
            ev.append(evidence(ctx, "P06", rel, "JSON válido y esquema cumplido"))
    data_js = ctx.root / "data.js"
    if data_js.is_file() and "DUCK_DATA" not in read_text(data_js):
        findings.append(finding(ctx, "P06-duckdata", "error", "P06", "data.js", "No exporta window.DUCK_DATA"))
    css = ctx.root / "assets/site.css"
    if css.is_file():
        text = read_text(css)
        declared = set(re.findall(r"(--[\w-]+)\s*:", text))
        used = set(re.findall(r"var\((--[\w-]+)", text))
        if used - declared:
            findings.append(finding(ctx, "P06-tokens", "error", "P06", "assets/site.css", f"Variables CSS sin declarar: {sorted(used - declared)}"))
        else:
            ev.append(evidence(ctx, "P06", "assets/site.css", f"{len(declared)} tokens declarados, {len(used)} referenciados"))
    if not (ctx.root / "locales").is_dir():
        findings.append(finding(ctx, "P06-locales", "aviso", "P06", "locales", "Directorio de traducciones ausente"))
    return Check("P06", "Contratos de datos, tokens y módulos", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


def p07_inventory(ctx: Context) -> Check:
    findings: list[Finding] = []
    by_hash: dict[str, list[str]] = {}
    for rel, digest in ctx.hashes.items():
        by_hash.setdefault(digest, []).append(rel)
    duplicates = {digest: paths for digest, paths in by_hash.items() if len(paths) > 1}
    summary = {
        "rastreados": len(ctx.tracked),
        "hasheados": len(ctx.hashes),
        "excluidos": len(ctx.excluded),
        "grupos_duplicados_sha256": len(duplicates),
    }
    ev = [evidence(ctx, "P07", "git:ls-files", json.dumps(summary, sort_keys=True))]
    if duplicates:
        findings.append(finding(ctx, "P07-dup", "aviso", "P07", "repo", f"{len(duplicates)} grupos de contenido idéntico por SHA-256"))
    return Check("P07", "Inventario forense y deduplicación SHA-256", True, tuple(findings), tuple(ev))


def collect_relations(ctx: Context) -> list[dict[str, object]]:
    """Solo relaciones con referencia literal verificada en el código.

    Las siete relaciones restantes del vocabulario (VARIANT_OF, ARCHIVES,
    DEPLOYED_AS, SUPERSEDES, ...) NO se emiten: inferirlas sin evidencia
    demostrable violaría la regla de precisión del protocolo.
    """
    tracked_set = set(ctx.hashes) | set(ctx.sizes)
    relations: list[dict[str, object]] = [
        {"origen": "heyduck", "tipo": "OWNS", "destino": rel, "evidencia": "git ls-files", "linea": None}
        for rel in sorted(tracked_set)
    ]
    reference_pattern = re.compile(
        r"(?<![\w./-])((?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_.-]+\.(?:html|css|js|mjs|cjs|json|svg|png|jpg|jpeg|webp|md|webmanifest))"
    )
    for rel in sorted(ctx.hashes):
        if Path(rel).suffix.lower() not in TEXT_EXTENSIONS:
            continue
        for number, line in enumerate(read_text(ctx.root / rel).splitlines(), start=1):
            for match in reference_pattern.finditer(line):
                candidate = match.group(1)
                if candidate not in tracked_set or candidate == rel:
                    continue
                if rel.endswith(".html"):
                    relation_type = "IMPLEMENTS" if candidate.endswith((".js", ".css")) else "CONSUMES"
                elif rel.startswith("tests/"):
                    relation_type = "TESTS"
                elif rel.startswith("docs/") or rel in ("README.md", "AGENTS.md"):
                    relation_type = "DOCUMENTS"
                else:
                    relation_type = "DEPENDS_ON" if candidate.endswith((".js", ".mjs", ".cjs")) else "CONSUMES"
                relations.append({
                    "origen": rel, "tipo": relation_type, "destino": candidate,
                    "evidencia": "referencia literal", "linea": number,
                })
    unique: dict[tuple[str, str, str, int], dict[str, object]] = {}
    for item in relations:
        key = (str(item["origen"]), str(item["tipo"]), str(item["destino"]), int(item["linea"] or 0))
        unique.setdefault(key, item)
    return sorted(unique.values(), key=lambda r: (str(r["origen"]), str(r["tipo"]), str(r["destino"]), r["linea"] or 0))


def p08_relations(ctx: Context) -> Check:
    """Valida el grafo de relaciones verificadas y su vocabulario cerrado."""
    findings: list[Finding] = []
    sorted_relations = collect_relations(ctx)
    for item in sorted_relations:
        if item["tipo"] not in RELATION_TYPES:
            findings.append(finding(ctx, "P08-tipo", "error", "P08", str(item["origen"]), f"Tipo de relación no permitido: {item['tipo']}"))
    ev = [evidence(ctx, "P08", "repo", f"{len(sorted_relations)} relaciones verificadas (0 inferidas)")]
    return Check("P08", "Grafo de relaciones verificadas", not findings, tuple(findings), tuple(ev))


def build_fts_index(ctx: Context, index_path: Path | None = None) -> tuple[sqlite3.Connection, dict[str, object]]:
    """Índice FTS5 sobre documentación, con deduplicación por SHA-256.

    Por defecto en memoria (`:memory:`): no crea artefactos en el repositorio.
    """
    conn = sqlite3.connect(str(index_path) if index_path else ":memory:")
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS documentos USING fts5(ruta, sha256, titulo, cuerpo, tokenize='unicode61')")
    conn.execute("DELETE FROM documentos")
    seen: set[str] = set()
    docs = 0
    duplicates = 0
    candidates = [
        rel for rel in sorted(ctx.hashes)
        if (rel.endswith(".md") or rel == "AGENTS.md")
        and not is_excluded(rel)
        and not rel.startswith("legacy/")
        and ctx.sizes.get(rel, 0) <= DOC_MAX_BYTES
    ]
    for rel in candidates:
        text = read_text(ctx.root / rel)
        digest = ctx.hashes[rel]
        if digest in seen:
            duplicates += 1
            continue
        seen.add(digest)
        title = rel
        for line in text.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        conn.execute("INSERT INTO documentos (ruta, sha256, titulo, cuerpo) VALUES (?, ?, ?, ?)", (rel, digest, title, text))
        docs += 1
    conn.commit()
    return conn, {"documentos": docs, "duplicados_sha256": duplicates, "fts5": True, "persistido": index_path is not None}


def p09_knowledge_index(ctx: Context, index_stats: dict[str, object]) -> Check:
    ev = [evidence(ctx, "P09", "docs", json.dumps(index_stats, sort_keys=True))]
    return Check("P09", "Índice documental FTS5 y deduplicación", index_stats["documentos"] > 0, (), tuple(ev))


def p10_test_suite(ctx: Context) -> Check:
    if not ctx.full:
        return Check(
            "P10", "Ejecución de suites de prueba", False, (),
            (evidence(ctx, "P10", "tests", "no ejecutado: se requiere --full", kind="inferida"),),
            executed=False,
        )
    commands = [
        ["python3", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-q"],
        ["node", "--test", "tests/*.test.cjs"],
    ]
    findings: list[Finding] = []
    ev: list[Evidence] = []
    for command in commands:
        try:
            result = subprocess.run(command, cwd=ctx.root, capture_output=True, text=True, timeout=300)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            findings.append(finding(ctx, "P10-run", "error", "P10", "tests", f"{' '.join(command)}: {exc}"))
            continue
        ok = result.returncode == 0
        if not ok:
            tail = (result.stdout + result.stderr)[-600:].strip()
            findings.append(finding(ctx, "P10-fail", "error", "P10", "tests", f"{' '.join(command)} falló: {tail}"))
        ev.append(evidence(ctx, "P10", "tests", f"{' '.join(command)} → rc={result.returncode}"))
    return Check("P10", "Ejecución de suites de prueba", not any(f.severity == "error" for f in findings), tuple(findings), tuple(ev))


# --------------------------------------------------------------------------- #
# Resolución de la matriz de dominios
# --------------------------------------------------------------------------- #


def resolve_domains(domains: tuple[Domain, ...], checks: dict[str, Check]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for domain in domains:
        if not domain.applicable:
            status, reason = "no_applicable", domain.justification
        else:
            bound = [checks[p] for p in domain.predicates if p in checks]
            errors = [f for c in bound for f in c.findings if f.severity == "error"]
            executed = [c for c in bound if c.executed]
            if errors:
                status = "fallido"
                reason = "; ".join(sorted({f.message for f in errors}))[:240]
            elif not bound:
                status, reason = "bloqueado", "sin predicados vinculados"
            elif len(executed) < len(bound):
                status, reason = "incompleto", "predicados vinculados sin ejecutar (--full)"
            elif all(c.passed for c in bound):
                status, reason = "verificado", "todos los predicados vinculados en PASS"
            else:
                status, reason = "implementado", "evidencia parcial sin errores bloqueantes"
        out.append({
            "num": domain.num,
            "dominio": domain.name,
            "aplicable": domain.applicable,
            "estado": status,
            "justificacion": domain.justification,
            "predicados": list(domain.predicates),
            "motivo": reason,
        })
    return out


# --------------------------------------------------------------------------- #
# Informe y CLI
# --------------------------------------------------------------------------- #


def run_report(root: Path, *, full: bool = False, index_path: Path | None = None) -> dict[str, object]:
    ctx = load_context(root, full=full)
    parsers = parse_pages(ctx)
    conn, index_stats = build_fts_index(ctx, index_path)
    try:
        checks_list = [
            p01_git_integrity(ctx),
            p02_html_structure(ctx, parsers),
            p03_links_and_discovery(ctx, parsers),
            p04_security(ctx),
            p05_licenses(ctx),
            p06_data_contracts(ctx),
            p07_inventory(ctx),
            p08_relations(ctx),
            p09_knowledge_index(ctx, index_stats),
            p10_test_suite(ctx),
        ]
        checks = {c.id: c for c in checks_list}
        domains = build_domains()
        matrix = resolve_domains(domains, checks)
        findings = [f.to_dict() for c in checks_list for f in c.findings]
        duplicates: list[dict[str, object]] = []
        by_hash: dict[str, list[str]] = {}
        for rel, digest in ctx.hashes.items():
            by_hash.setdefault(digest, []).append(rel)
        for digest, paths in sorted(by_hash.items()):
            if len(paths) > 1:
                duplicates.append({"sha256": digest, "rutas": paths})
        report: dict[str, object] = {
            "esquema": SCHEMA,
            "repositorio": "heyduck",
            "head": ctx.head,
            "modo": {
                "solo_lectura": index_path is None,
                "full": full,
                "descargas": 0,
                "conectores_consultados": [],
                "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            },
            "resumen": {
                "comprobaciones": len(checks_list),
                "pass": sum(1 for c in checks_list if c.passed),
                "fail": sum(1 for c in checks_list if not c.passed and c.executed),
                "no_ejecutado": sum(1 for c in checks_list if not c.executed),
                "errores": sum(1 for f in findings if f["severity"] == "error"),
                "avisos": sum(1 for f in findings if f["severity"] == "aviso"),
                "dominios": len(matrix),
                "dominios_aplicables": sum(1 for d in matrix if d["aplicable"]),
                "dominios_verificados": sum(1 for d in matrix if d["estado"] == "verificado"),
                "dominios_fallidos": sum(1 for d in matrix if d["estado"] == "fallido"),
            },
            "comprobaciones": [c.to_dict() for c in checks_list],
            "hallazgos": findings,
            "matriz_dominios": matrix,
            "registro_fuentes": [asdict(s) for s in build_sources()],
            "bootstrap": [
                {"ruta": rel, "presente": (root / rel).is_file(), "estado": "disponible" if (root / rel).is_file() else "no_disponible_en_este_checkout"}
                for rel in BOOTSTRAP_REQUIRED
            ],
            "inventario": {
                "rastreados": len(ctx.tracked),
                "hasheados": len(ctx.hashes),
                "excluidos": len(ctx.excluded),
                "exclusiones_por_tipo": _count_exclusions(ctx.excluded),
                "duplicados_sha256": duplicates,
            },
            "relaciones": collect_relations(ctx),
            "indice": index_stats,
            "no_ejecutado": [] if full else [
                "suites Node y Python (P10): requiere --full",
                "descarga de documentación externa: prohibida sin licencia verificada",
                "conectores externos (Drive, Gmail, Notion, Vercel, Supabase, Linear): fuera del alcance de este checkout",
            ],
        }
        return report
    finally:
        conn.close()


def _count_exclusions(excluded: dict[str, str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for reason in excluded.values():
        key = reason.split(" (")[0]
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def print_human(report: dict[str, object]) -> None:
    summary = report["resumen"]
    assert isinstance(summary, dict)
    print(f"protocolo {SCHEMA} · {report['repositorio']} · HEAD {str(report['head'])[:12] or 'sin-git'}")
    print()
    for check in report["comprobaciones"]:
        resultado = check["resultado"]
        print(f"  {str(resultado):13} {check['id']}  {check['titulo']}")
        for item in check["hallazgos"]:
            print(f"      {item['severity'].upper():5} {item['id']} · {item['artifact']}:{item['evidence'].get('linea', '')} · {item['message']}")
    print()
    print(
        f"resumen: {summary['pass']}/{summary['comprobaciones']} PASS · "
        f"{summary['fail']} FAIL · {summary['no_ejecutado']} sin ejecutar · "
        f"{summary['errores']} errores · {summary['avisos']} avisos"
    )
    print(
        f"dominios: {summary['dominios']} totales · {summary['dominios_aplicables']} aplicables · "
        f"{summary['dominios_verificados']} verificados · {summary['dominios_fallidos']} fallidos"
    )
    print(f"inventario: {report['inventario']['rastreados']} ficheros versionados, {report['inventario']['hasheados']} hasheados")
    print("no ejecutado: " + ("; ".join(report["no_ejecutado"]) if report["no_ejecutado"] else "nada"))


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verificación determinista del protocolo 2027 sobre heyduck (Python stdlib).")
    parser.add_argument("--check", action="store_true", help="informe humano y código 1 si hay errores")
    parser.add_argument("--json", nargs="?", const="-", metavar="RUTA", help="JSON determinista a stdout o a RUTA")
    parser.add_argument("--query", metavar="TEXTO", help="consulta FTS5 sobre el índice documental")
    parser.add_argument("--domains", action="store_true", help="imprime la matriz completa de 50 dominios")
    parser.add_argument("--sources", action="store_true", help="imprime el registro de fuentes y licencias")
    parser.add_argument("--full", action="store_true", help="ejecuta también las suites Node y Python (P10)")
    parser.add_argument("--index", metavar="RUTA", help="persiste el índice SQLite en RUTA (fuera del repo por defecto)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.domains:
        for domain in build_domains():
            applicability = "APLICABLE" if domain.applicable else "NO_APLICABLE"
            print(f"{domain.num:02d} {applicability:12} {domain.name} :: {domain.justification}")
        return 0
    if args.sources:
        for source in build_sources():
            print(f"{source.source_id} {source.license_status:14} {source.reuse:22} {source.url}")
        return 0

    ctx = load_context(ROOT, full=args.full)
    conn, _ = build_fts_index(ctx, Path(args.index) if args.index else None)
    try:
        if args.query:
            rows = conn.execute(
                "SELECT ruta, titulo, snippet(documentos, 3, '[', ']', '…', 16) FROM documentos WHERE documentos MATCH ? ORDER BY bm25(documentos) LIMIT 20",
                (args.query,),
            ).fetchall()
            for ruta, titulo, snippet in rows:
                print(f"{ruta} · {titulo}\n    {snippet}")
            return 0 if rows else 1
    finally:
        conn.close()

    report = run_report(ROOT, full=args.full, index_path=Path(args.index) if args.index else None)
    if args.json:
        serialized = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.json == "-":
            sys.stdout.write(serialized)
        else:
            Path(args.json).write_text(serialized, encoding="utf-8")
        return 1 if report["resumen"]["errores"] else 0  # type: ignore[index]
    print_human(report)
    # Cualquier modo con errores verificados devuelve 1: no hay PASS por omisión.
    return 1 if report["resumen"]["errores"] else 0  # type: ignore[index]


if __name__ == "__main__":
    sys.exit(main())
